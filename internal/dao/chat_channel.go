package dao

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/channels/core"
	"multirag/internal/entity"
)

var (
	ErrChannelAccess = errors.New("no authorization")
	ErrChannelConfig = errors.New("channel config must contain public settings only")
)

type ChatChannelDAO struct {
	actorID string
}

// ForActor returns a request-local copy. Recheck delegated writes under the row
// lock so a revoked membership cannot authorize a previously queued mutation.
func (dao ChatChannelDAO) ForActor(userID string) *ChatChannelDAO {
	dao.actorID = userID
	return &dao
}

// An authenticated user ID alone is not proof of ownership. Match the
// personal-owner projection in api/identity/legacy_owner.py for JWT and SDK.
func (dao *ChatChannelDAO) checkPersonalTenant(tx *gorm.DB) error {
	if dao.actorID == "" {
		return nil // Internal DAO operations have no request principal.
	}
	var owners []string
	err := tx.Table("t_ai_user_tenants AS membership").
		Joins("JOIN t_ai_tenants AS tenant ON tenant.id = membership.tenant_id").
		Where("membership.user_id = ? AND tenant.id = ? AND membership.role = 'owner'", dao.actorID, dao.actorID).
		Where("membership.status = '1' AND tenant.status = '1'").
		Limit(2).Pluck("tenant.id", &owners).Error
	if err != nil {
		return err
	}
	if len(owners) != 1 {
		return ErrChannelAccess
	}
	return nil
}

func NewChatChannel() *ChatChannelDAO {
	return &ChatChannelDAO{}
}

func (dao *ChatChannelDAO) Create(ctx context.Context, db *gorm.DB, channel *entity.ChatChannel) error {
	if channel == nil || channel.ID == "" || channel.TenantID == "" {
		return fmt.Errorf("channel and tenant IDs are required")
	}
	config, err := publicChannelConfig(channel.Config)
	if err != nil {
		return err
	}
	channel.Config = config
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if err := dao.checkPersonalTenant(tx.Clauses(clause.Locking{Strength: "SHARE"})); err != nil {
			return err
		}
		if err := checkChannelDialog(tx, channel.TenantID, channel.ChatID); err != nil {
			return err
		}
		return tx.Create(channel).Error
	})
}

// GetByIDOnly is for service authorization and insert readback. It is not an access check.
func (dao *ChatChannelDAO) GetByIDOnly(ctx context.Context, db *gorm.DB, id string) (*entity.ChatChannel, error) {
	if err := dao.checkPersonalTenant(db.WithContext(ctx)); err != nil {
		return nil, err
	}
	var channel entity.ChatChannel
	if err := db.WithContext(ctx).Where("id = ?", id).First(&channel).Error; err != nil {
		return nil, err
	}
	if err := protectChannel(db.WithContext(ctx), &channel); err != nil {
		return nil, err
	}
	return &channel, nil
}

func (dao *ChatChannelDAO) GetByID(ctx context.Context, db *gorm.DB, id string, tenantID string) (*entity.ChatChannel, error) {
	var channel entity.ChatChannel
	if err := db.WithContext(ctx).Where("id = ? AND tenant_id = ?", id, tenantID).First(&channel).Error; err != nil {
		return nil, err
	}
	if err := protectChannel(db.WithContext(ctx), &channel); err != nil {
		return nil, err
	}
	return &channel, nil
}

func (dao *ChatChannelDAO) UpdateByID(ctx context.Context, db *gorm.DB, id string, tenantID string, updates map[string]any) error {
	if len(updates) == 0 {
		return nil
	}
	values := make(map[string]any, len(updates))
	for field, value := range updates {
		switch field {
		case "name", "channel", "chat_id", "status":
			values[field] = value
		case "config":
			config, err := publicChannelConfig(value)
			if err != nil {
				return err
			}
			values[field] = config
		default:
			return fmt.Errorf("invalid channel update field")
		}
	}
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		scope := tx.Model(&entity.ChatChannel{}).Where("id = ? AND tenant_id = ?", id, tenantID)
		if err := dao.lockUnmanagedChannel(tx, id, tenantID); err != nil {
			return err
		}
		if value, ok := values["chat_id"]; ok && value != nil {
			var chatID *string
			switch v := value.(type) {
			case string:
				chatID = &v
			case *string:
				chatID = v
			default:
				return fmt.Errorf("invalid channel dialog ID")
			}
			if err := checkChannelDialog(tx, tenantID, chatID); err != nil {
				return err
			}
		}
		// In standalone mode a rebind, re-enable or policy change must never
		// revive credentials from an earlier pairing, even after an A/B/A update.
		_, binding := values["chat_id"]
		_, status := values["status"]
		_, config := values["config"]
		if binding || status || config {
			controlled, err := HasChannelControl(tx)
			if err != nil {
				return err
			}
			if !controlled {
				values["generation"] = gorm.Expr("CASE WHEN channel IN ? THEN generation + 1 ELSE generation END", core.StandaloneProviders())
			}
		}
		return scope.Updates(values).Error
	})
}

func (dao *ChatChannelDAO) DeleteByID(ctx context.Context, db *gorm.DB, id string, tenantID string) error {
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if err := dao.lockUnmanagedChannel(tx, id, tenantID); err != nil {
			return err
		}
		return tx.Where("id = ? AND tenant_id = ?", id, tenantID).Delete(&entity.ChatChannel{}).Error
	})
}

func (dao *ChatChannelDAO) ListByTenantID(ctx context.Context, db *gorm.DB, tenantID string) ([]*entity.ChatChannelListResponse, error) {
	if err := dao.checkPersonalTenant(db.WithContext(ctx)); err != nil {
		return nil, err
	}
	results := make([]*entity.ChatChannelListResponse, 0)
	err := db.WithContext(ctx).Table("t_ai_chat_channels AS channel").
		Select("channel.id, channel.name, channel.channel, channel.chat_id, channel.status, dialog.name AS dialog_name").
		Joins("LEFT JOIN t_ai_dialogs AS dialog ON dialog.id = channel.chat_id AND dialog.tenant_id = channel.tenant_id AND dialog.status = '1'").
		Where("channel.tenant_id = ?", tenantID).
		Order("channel.create_time DESC, channel.id ASC").
		Scan(&results).Error
	return results, err
}

func checkChannelDialog(tx *gorm.DB, tenantID string, chatID *string) error {
	if chatID == nil {
		return nil
	}
	return tx.Clauses(clause.Locking{Strength: "SHARE"}).
		Select("id").Where("id = ? AND tenant_id = ? AND status = ?", *chatID, tenantID, "1").First(&entity.Chat{}).Error
}

func (dao *ChatChannelDAO) lockUnmanagedChannel(tx *gorm.DB, id, tenantID string) error {
	var row entity.ChatChannel
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).
		Where("id = ? AND tenant_id = ?", id, tenantID).First(&row).Error; err != nil {
		return err
	}
	if err := dao.checkPersonalTenant(tx.Clauses(clause.Locking{Strength: "SHARE"})); err != nil {
		return err
	}
	if dao.actorID != "" && dao.actorID != tenantID {
		err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Select("t_ai_user_tenants.id").
			Joins("JOIN t_ai_tenants AS tenant ON tenant.id = t_ai_user_tenants.tenant_id AND tenant.status = '1'").
			Where("tenant_id = ? AND user_id = ? AND t_ai_user_tenants.status = '1' AND role IN ?", tenantID, dao.actorID, []string{"owner", "admin"}).
			First(&entity.UserTenant{}).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return ErrChannelAccess
		}
		if err != nil {
			return err
		}
	}
	if err := protectChannel(tx, &row); err != nil {
		return err
	}
	if row.Managed {
		return ErrChannelAccess
	}
	return nil
}

// HasChannelControl distinguishes a standalone Go install from Python's
// managed schema. Never fall back to standalone mode during a partial migration.
func HasChannelControl(tx *gorm.DB) (bool, error) {
	var tables int
	err := tx.Raw(`SELECT num_nonnulls(to_regclass('t_ai_channel_bindings'),
		to_regclass('t_ai_channel_secrets'), to_regclass('t_ai_identity_provider_channel_links'))`).Scan(&tables).Error
	if err != nil {
		return false, err
	}
	switch tables {
	case 0:
		return false, nil
	case 3:
		return true, nil
	default:
		return false, errors.New("incomplete channel control schema")
	}
}

// Never return historical plaintext, or allow replacement/deletion of a row
// whose secrets, bindings or enterprise identity belong to the control plane.
func protectChannel(tx *gorm.DB, row *entity.ChatChannel) error {
	controlled, err := HasChannelControl(tx)
	if err != nil {
		return err
	}
	if _, err := publicChannelConfig(row.Config); err != nil || (row.Generation > 1 && (controlled || !core.StandaloneProvider(row.Channel))) {
		row.Managed = true
	} else if controlled {
		err := tx.Raw(`SELECT EXISTS (SELECT 1 FROM t_ai_channel_bindings WHERE channel_id = ?)
			OR EXISTS (SELECT 1 FROM t_ai_channel_secrets WHERE channel_id = ?)
			OR EXISTS (SELECT 1 FROM t_ai_identity_provider_channel_links WHERE channel_id = ? AND tenant_id = ?)`,
			row.ID, row.ID, row.ID, row.TenantID).Scan(&row.Managed).Error
		if err != nil {
			return err
		}
	}
	if row.Managed {
		row.Config = entity.JSONMap{}
	}
	return nil
}

func publicChannelConfig(value any) (entity.JSONMap, error) {
	raw, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	var config entity.JSONMap
	if err := json.Unmarshal(raw, &config); err != nil {
		return nil, err
	}
	if config == nil {
		config = entity.JSONMap{}
	}
	if channelConfigContainsSecret(map[string]any(config)) {
		return nil, ErrChannelConfig
	}
	return config, nil
}

func channelConfigContainsSecret(value any) bool {
	switch nested := value.(type) {
	case map[string]any:
		for key, child := range nested {
			key = strings.ToLower(strings.TrimSpace(key))
			if key == "credential" {
				if _, ok := child.(map[string]any); !ok {
					return true
				}
			}
			if key == "key" || strings.HasSuffix(key, "_key") || key == "apikey" || key == "api-key" ||
				key == "credentials" || key == "ciphertext" || key == "qr" || key == "qr_data_url" || key == "pairing" ||
				strings.Contains(key, "secret") || strings.Contains(key, "token") ||
				strings.Contains(key, "password") || strings.Contains(key, "passwd") ||
				strings.Contains(key, "authorization") || strings.Contains(key, "cookie") ||
				channelConfigContainsSecret(child) {
				return true
			}
		}
	case []any:
		for _, child := range nested {
			if channelConfigContainsSecret(child) {
				return true
			}
		}
	}
	return false
}

// ChannelAccounts returns only valid, enabled standalone bindings. Presence
// of even a partial managed schema must never permit a second channel owner.
// Filter at the source so a malformed row cannot disable unrelated accounts.
func ChannelAccounts(ctx context.Context, db *gorm.DB, id string) ([]core.Account, error) {
	tx := db.WithContext(ctx)
	controlled, err := HasChannelControl(tx)
	if err != nil || controlled {
		return nil, err
	}
	var accounts []core.Account
	q := tx.Table("t_ai_chat_channels AS c").
		Select(`c.channel AS provider,c.tenant_id, c.id AS channel_id, c.chat_id AS dialog_id, c.generation,
       (c.config <> '{"private_chat_only":false}'::jsonb) AS private_only`).
		Joins("JOIN t_ai_dialogs d ON d.id=c.chat_id AND d.tenant_id=c.tenant_id AND d.status='1'").
		Joins("JOIN t_ai_tenants t ON t.id=c.tenant_id AND t.status='1'").
		Joins("JOIN t_ai_users u ON u.id=c.tenant_id AND u.status='1'").
		Where("c.channel IN ?", core.StandaloneProviders()).Where("c.status=1 AND c.generation>=1 AND c.chat_id<>'' AND c.id<>''").
		Where(`c.config IN ('{}'::jsonb,'{"private_chat_only":true}'::jsonb,'{"private_chat_only":false}'::jsonb)`).
		Where("EXISTS (SELECT 1 FROM t_ai_user_tenants m WHERE m.user_id=c.tenant_id AND m.tenant_id=c.tenant_id AND m.role='owner' AND m.status='1')")
	if id != "" {
		q = q.Where("c.id=?", id)
	}
	err = q.Order("c.id").Scan(&accounts).Error
	return accounts, err
}

func CurrentChannelAccount(ctx context.Context, db *gorm.DB, a core.Account) error {
	if a.ChannelID == "" {
		return ErrChannelAccess
	}
	rows, err := ChannelAccounts(ctx, db, a.ChannelID)
	if err != nil {
		return err
	}
	if len(rows) != 1 || rows[0] != a {
		return ErrChannelAccess
	}
	return nil
}
