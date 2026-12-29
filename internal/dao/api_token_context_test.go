package dao_test

import (
	"context"
	"errors"
	"testing"

	"github.com/google/uuid"
	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

// A caller may combine token and conversation changes in an existing transaction.
// Verify isolation from a second connection, including when the query has clauses.
func TestChatAndTokenTransactionContext(t *testing.T) {
	t.Setenv("DISABLE_SDK", "")
	s := scratch.New(t)
	ctx := t.Context()
	status := "1"
	tenant := &entity.Tenant{ID: "owner", Status: &status}
	if err := s.DB.AutoMigrate(tenant, &entity.APIToken{}, &entity.ChatSession{}); err != nil {
		t.Fatal(err)
	}
	if err := s.DB.Create(tenant).Error; err != nil {
		t.Fatal(err)
	}
	tokens := dao.NewAPITokenDAO()
	sessions := dao.NewChatSessionDAO()
	key := uuid.NewString()
	committed := func(want int) {
		t.Helper()
		var keys, conversations int
		err := s.Read.QueryRowContext(ctx, "SELECT (SELECT count(*) FROM t_ai_api_tokens WHERE tenant_id=$1), (SELECT count(*) FROM t_ai_conversations WHERE dialog_id=$2)", tenant.ID, "chat").Scan(&keys, &conversations)
		if err != nil || keys != want || conversations != want {
			t.Fatalf("committed keys=%d conversations=%d, want %d: %v", keys, conversations, want, err)
		}
	}
	if missing, err := tokens.GetByAPIToken(ctx, s.DB, key); err != nil || missing != nil {
		t.Fatalf("missing token must be distinguishable from database errors: %v", err)
	}
	committed(0)
	rollback := errors.New("roll back both records")
	for _, abort := range []bool{true, false} {
		err := s.DB.Transaction(func(tx *gorm.DB) error {
			if err := tokens.Create(ctx, tx, &entity.APIToken{TenantID: tenant.ID, Token: key}); err != nil {
				return err
			}
			if err := sessions.Create(ctx, tx, &entity.ChatSession{ID: "session", DialogID: "chat"}); err != nil {
				return err
			}
			token, err := tokens.GetByAPIToken(ctx, tx, key)
			if err != nil || token == nil || token.TenantID != tenant.ID {
				t.Fatalf("token in transaction: %v", err)
			}
			if _, err = sessions.GetBySessionIDAndChatID(ctx, tx.Where("id <> ?", "session"), "session", "chat"); !errors.Is(err, gorm.ErrRecordNotFound) {
				t.Fatalf("lost transaction predicate: %v", err)
			}
			if _, err = sessions.GetBySessionIDAndChatID(ctx, tx, "session", "chat"); err != nil {
				return err
			}
			committed(0)
			if abort {
				return rollback
			}
			return nil
		})
		if abort {
			if !errors.Is(err, rollback) {
				t.Fatalf("unexpected transaction failure: %v", err)
			}
			committed(0)
		} else if err != nil {
			t.Fatal(err)
		}
	}
	committed(1)
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := tokens.BackfillBeta(canceled, s.DB, tenant.ID, key, uuid.NewString()); !errors.Is(err, context.Canceled) {
		t.Fatalf("backfill: %v", err)
	}
	if _, err := tokens.DeleteByTenantIDAndToken(canceled, s.DB, tenant.ID, key); !errors.Is(err, context.Canceled) {
		t.Fatalf("delete token: %v", err)
	}
	if err := sessions.DeleteByID(canceled, s.DB, "session"); !errors.Is(err, context.Canceled) {
		t.Fatalf("delete session: %v", err)
	}
	if _, err := tokens.GetByAPIToken(canceled, s.DB, key); !errors.Is(err, context.Canceled) {
		t.Fatalf("read token: %v", err)
	}
	committed(1)
	var unchanged bool
	if err := s.Read.QueryRowContext(ctx, "SELECT beta IS NULL FROM t_ai_api_tokens WHERE tenant_id=$1 AND token=$2", tenant.ID, key).Scan(&unchanged); err != nil || !unchanged {
		t.Fatalf("canceled backfill mutated the key: %v", err)
	}
}

func TestStartupRejectsCanceledContextBeforeOpeningDatabase(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	before := dao.DB
	if err := dao.InitDB(ctx, true); !errors.Is(err, context.Canceled) || dao.DB != before {
		t.Fatalf("database initialized after cancellation: %v", err)
	}
	if err := dao.RunMigrations(ctx, nil); !errors.Is(err, context.Canceled) {
		t.Fatalf("migration ignored cancellation: %v", err)
	}
	if err := dao.SeedCanvasTemplates(ctx, nil); !errors.Is(err, context.Canceled) {
		t.Fatalf("seeding ignored cancellation: %v", err)
	}
}
