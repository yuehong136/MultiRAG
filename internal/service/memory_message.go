package service

import (
	"context"
	"errors"
	"fmt"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
)

var ErrMemoryUnavailable = errors.New("memory is unavailable or unauthorized")

func (s *MemoryService) ForgetMessage(ctx context.Context, userID, memoryID string, messageID int64) error {
	return s.withMemoryWrite(ctx, userID, memoryID, messageID, func(ctx context.Context, memory *entity.Memory) error {
		store := s.messageStore
		if store == nil {
			store, _ = engine.Get().(types.MemoryMessageStore)
		}
		if store == nil {
			return types.ErrMemoryWriteUnavailable
		}
		_, err := store.ForgetMemoryMessage(ctx, memory.TenantID, memory.ID, messageID, time.Now().UTC())
		return err
	})
}

func (s *MemoryService) withMemoryWrite(ctx context.Context, userID, memoryID string, messageID int64, write func(context.Context, *entity.Memory) error) error {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return err
	}
	if _, _, err := types.MemoryMessageAddress(userID, memoryID, messageID); err != nil {
		return ErrMemoryUnavailable
	}
	if dao.DB == nil {
		return fmt.Errorf("memory SQL unavailable")
	}
	// Acquisition and authorization reads honor the request. The transaction's
	// lifetime must outlive cancellation once an uncancellable native RPC has
	// started: database/sql otherwise rolls it back and drops authority locks
	// while that RPC can still write. Return the pinned connection only after
	// the store has drained its write/readback/close.
	return dao.DB.WithContext(ctx).Connection(func(conn *gorm.DB) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		return conn.Session(&gorm.Session{NewDB: true, Context: context.WithoutCancel(ctx)}).Transaction(func(tx *gorm.DB) error {
			tx = tx.WithContext(ctx)
			var memory entity.Memory
			legacy, err := legacyMemoryQuery(tx)
			if err != nil {
				return err
			}
			strength := "SHARE"
			// An extraction must not race a status change or forget operation
			// between its final source read and the last extracted write.
			if messageID > 0 {
				strength = "UPDATE"
			}
			if err := legacy.Clauses(clause.Locking{Strength: strength}).Where("m.id=?", memoryID).Take(&memory).Error; err != nil {
				if errors.Is(err, gorm.ErrRecordNotFound) {
					return ErrMemoryUnavailable
				}
				return err
			}
			if memory.TenantID != userID && memory.Permissions != "team" {
				return ErrMemoryUnavailable
			}
			// Hold current actor/tenant/membership authority through the external
			// write. Invitations, revoked members and inactive owners fail closed.
			if err := AuthorizeLinkTenant(tx, userID, memory.TenantID); err != nil {
				if errors.Is(err, ErrLinkUnavailable) {
					return ErrMemoryUnavailable
				}
				return err
			}
			if err := write(ctx, &memory); err != nil {
				return err
			}
			return ctx.Err()
		})
	})
}

func (s *MemoryService) UpdateMessageStatus(ctx context.Context, userID, memoryID string, messageID int64, status bool) (bool, error) {
	err := s.withMemoryWrite(ctx, userID, memoryID, messageID, func(ctx context.Context, memory *entity.Memory) error {
		if s.docEngine == nil {
			return types.ErrMemoryWriteUnavailable
		}
		index, id, err := types.MemoryMessageAddress(memory.TenantID, memory.ID, messageID)
		if err != nil {
			return err
		}
		v := 0
		if status {
			v = 1
		}
		err = s.docEngine.UpdateChunks(ctx, map[string]any{"id": id}, map[string]any{"status": v}, index, memory.ID)
		if errors.Is(err, types.ErrMemoryMessageNotFound) {
			return ErrMemoryUnavailable
		}
		return err
	})
	return err == nil, err
}

// legacyMemoryQuery keeps Python-managed revision history behind its publication,
// content-hash and source-scope checks. These optional tables are absent in a
// Go-only schema. Failure to inspect or read them must not grant access.
func legacyMemoryQuery(db *gorm.DB) (*gorm.DB, error) {
	return scopedLegacyMemoryQuery(db, false)
}

func scopedLegacyMemoryQuery(db *gorm.DB, deleting bool) (*gorm.DB, error) {
	var tables struct{ Managed, Sources, Admissions, Fences bool }
	var probe string
	switch db.Dialector.Name() {
	case "postgres":
		probe = `SELECT to_regclass('t_ai_memory_managed_states') IS NOT NULL AS managed,
 to_regclass('t_ai_memory_source_states') IS NOT NULL AS sources,
 to_regclass('t_ai_memory_writer_admissions') IS NOT NULL AS admissions,
 to_regclass('t_ai_memory_writer_fences') IS NOT NULL AS fences`
	case "mysql":
		probe = `SELECT EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='t_ai_memory_managed_states') AS managed,
 EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='t_ai_memory_source_states') AS sources,
 EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='t_ai_memory_writer_admissions') AS admissions,
 EXISTS(SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='t_ai_memory_writer_fences') AS fences`
	default:
		return nil, errors.New("memory policy probe unavailable")
	}
	if err := db.Session(&gorm.Session{NewDB: true}).Raw(probe).Scan(&tables).Error; err != nil {
		return nil, err
	}
	q := db.Table("t_ai_memories AS m").Select("m.*")
	if tables.Managed {
		q = q.Where("NOT EXISTS (SELECT 1 FROM t_ai_memory_managed_states g WHERE g.memory_id=m.id)")
	}
	if tables.Sources {
		q = q.Where("NOT EXISTS (SELECT 1 FROM t_ai_memory_source_states s WHERE s.memory_id=m.id)")
	}
	if tables.Admissions {
		q = q.Where("NOT EXISTS (SELECT 1 FROM t_ai_memory_writer_admissions a WHERE a.memory_id=m.id AND (a.tenant_id<>m.tenant_id OR a.publication_state<>'ready'))")
	}
	if deleting && tables.Fences {
		q = q.Where("NOT EXISTS (SELECT 1 FROM t_ai_memory_writer_fences f WHERE f.memory_id=m.id)")
	}
	return q, nil
}

func (s *MemoryService) UpdateMessage(ctx context.Context, userID, memoryID string, messageID int64, status bool) (bool, error) {
	return s.UpdateMessageStatus(ctx, userID, memoryID, messageID, status)
}
