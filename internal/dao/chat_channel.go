package dao

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/entity"
)

type ChatChannelDAO struct{}

func NewChatChannel() *ChatChannelDAO {
	return &ChatChannelDAO{}
}

func (dao *ChatChannelDAO) Create(channel *entity.ChatChannel) error {
	if channel == nil || channel.ID == "" || channel.TenantID == "" {
		return fmt.Errorf("channel and tenant IDs are required")
	}
	config, err := publicChannelConfig(channel.Config)
	if err != nil {
		return err
	}
	channel.Config = config
	return DB.Transaction(func(tx *gorm.DB) error {
		if err := checkChannelDialog(tx, channel.TenantID, channel.ChatID); err != nil {
			return err
		}
		return tx.Create(channel).Error
	})
}

func (dao *ChatChannelDAO) GetByID(id string, tenantID string) (*entity.ChatChannel, error) {
	var channel entity.ChatChannel
	if err := DB.Where("id = ? AND tenant_id = ?", id, tenantID).First(&channel).Error; err != nil {
		return nil, err
	}
	if _, err := publicChannelConfig(channel.Config); err != nil {
		// A legacy public-config row can contain credentials. Keep it out of the DAO read result.
		channel.Config = entity.JSONMap{}
	}
	return &channel, nil
}

func (dao *ChatChannelDAO) UpdateByID(id string, tenantID string, updates map[string]any) error {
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
	return DB.Transaction(func(tx *gorm.DB) error {
		scope := tx.Model(&entity.ChatChannel{}).Where("id = ? AND tenant_id = ?", id, tenantID)
		if err := lockUnmanagedChannel(tx, id, tenantID); err != nil {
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
		return scope.Updates(values).Error
	})
}

func (dao *ChatChannelDAO) DeleteByID(id string, tenantID string) error {
	return DB.Transaction(func(tx *gorm.DB) error {
		if err := lockUnmanagedChannel(tx, id, tenantID); err != nil {
			return err
		}
		return tx.Where("id = ? AND tenant_id = ?", id, tenantID).Delete(&entity.ChatChannel{}).Error
	})
}

func (dao *ChatChannelDAO) ListByTenantID(tenantID string) ([]*entity.ChatChannelListResponse, error) {
	results := make([]*entity.ChatChannelListResponse, 0)
	err := DB.Table("t_ai_chat_channels AS channel").
		Select("channel.id, channel.name, channel.channel, channel.chat_id, channel.status, dialog.name AS dialog_name").
		Joins("LEFT JOIN t_ai_dialogs AS dialog ON dialog.id = channel.chat_id AND dialog.tenant_id = channel.tenant_id").
		Where("channel.tenant_id = ?", tenantID).
		Order("channel.create_time DESC, channel.id ASC").
		Scan(&results).Error
	return results, err
}

func checkChannelDialog(tx *gorm.DB, tenantID string, chatID *string) error {
	if chatID == nil {
		return nil
	}
	return tx.Select("id").Where("id = ? AND tenant_id = ?", *chatID, tenantID).First(&entity.Chat{}).Error
}

func lockUnmanagedChannel(tx *gorm.DB, id, tenantID string) error {
	var row entity.ChatChannel
	err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).
		Select("id").Where("id = ? AND tenant_id = ?", id, tenantID).First(&row).Error
	if err != nil {
		return err
	}
	// The Python control plane owns generation changes, encrypted secrets and identity links.
	var managed bool
	err = tx.Raw(`SELECT EXISTS (SELECT 1 FROM t_ai_channel_bindings WHERE channel_id = ?)
		OR EXISTS (SELECT 1 FROM t_ai_channel_secrets WHERE channel_id = ?)
		OR EXISTS (SELECT 1 FROM t_ai_identity_provider_channel_links WHERE channel_id = ? AND tenant_id = ?)`,
		id, id, id, tenantID).Scan(&managed).Error
	if err != nil {
		return err
	}
	if managed {
		return errors.New("channel is managed by the channel control plane")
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
		return nil, fmt.Errorf("channel config must contain public settings only")
	}
	return config, nil
}

func channelConfigContainsSecret(value any) bool {
	switch nested := value.(type) {
	case map[string]any:
		for key, child := range nested {
			key = strings.ToLower(strings.TrimSpace(key))
			if key == "key" || strings.HasSuffix(key, "_key") ||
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
