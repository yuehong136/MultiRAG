package dao_test

import (
	"context"
	"errors"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestConnectorTransactionContext(t *testing.T) {
	s := scratch.New(t)
	ctx := t.Context()
	connectors := dao.NewConnectorDAO()
	if err := s.DB.AutoMigrate(&entity.Connector{}, &entity.UserTenant{}, &entity.Connector2Kb{}); err != nil {
		t.Fatal(err)
	}
	row := &entity.Connector{ID: "conn", TenantID: "owner", Name: "feed", Source: "rest-api", InputType: "poll", Status: "5", Config: entity.JSONMap{"state": "ready"}}
	committed := func(want int) {
		t.Helper()
		var count int
		var name string
		err := s.Read.QueryRowContext(ctx, "SELECT count(*), COALESCE(MIN(name),'') FROM t_ai_connectors WHERE id=$1", row.ID).Scan(&count, &name)
		if err != nil || count != want || (want == 1 && name != "feed") {
			t.Fatalf("visible rows %d name %q, want %d: %v", count, name, want, err)
		}
	}
	abort := errors.New("rollback connector changes")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := connectors.Create(ctx, tx, row); err != nil {
			return err
		}
		committed(0)
		if err := connectors.UpdateByID(ctx, tx, row.ID, map[string]interface{}{"name": "updated"}); err != nil {
			return err
		}
		got, err := connectors.GetByID(ctx, tx, row.ID)
		if err != nil || got == nil || got.Name != "updated" {
			t.Fatalf("transactional read: %#v %v", got, err)
		}
		list, err := connectors.ListByTenantID(ctx, tx, row.TenantID)
		if err != nil || len(list) != 1 || list[0].ID != row.ID {
			t.Fatalf("owner list: %v %v", list, err)
		}
		if other, err := connectors.ListByTenantID(ctx, tx, "other"); err != nil || len(other) != 0 {
			t.Fatalf("foreign list: %v %v", other, err)
		}
		detail, err := connectors.GetAccessibleDetail(ctx, tx, row.ID, row.TenantID)
		if err != nil || detail == nil || detail.Name != "updated" {
			t.Fatalf("owner detail: %v %v", detail, err)
		}
		if _, err := connectors.GetAccessibleDetail(ctx, tx, row.ID, "other"); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("foreign detail: %v", err)
		}
		committed(0)
		return abort
	})
	if !errors.Is(err, abort) {
		t.Fatal(err)
	}
	committed(0)
	if err := connectors.Create(ctx, s.DB, row); err != nil {
		t.Fatal(err)
	}
	committed(1)
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := connectors.GetByID(canceled, s.DB, row.ID); !errors.Is(err, context.Canceled) {
		t.Fatalf("query: %v", err)
	}
	if _, err := connectors.ListByDatasetID(canceled, s.DB, "kb", row.TenantID); !errors.Is(err, context.Canceled) {
		t.Fatalf("linked list: %v", err)
	}
	if _, err := connectors.LinkDatasetConnectors(canceled, s.DB, "kb", row.TenantID, nil); !errors.Is(err, context.Canceled) {
		t.Fatalf("replace links: %v", err)
	}
	if err := connectors.UpdateByID(canceled, s.DB, row.ID, map[string]interface{}{"name": "other"}); !errors.Is(err, context.Canceled) {
		t.Fatalf("update: %v", err)
	}
	if err := connectors.DeleteByID(canceled, s.DB, row.ID); !errors.Is(err, context.Canceled) {
		t.Fatalf("delete: %v", err)
	}
	committed(1)
	if err := connectors.DeleteByID(ctx, s.DB, row.ID); err != nil {
		t.Fatal(err)
	}
	committed(0)
}
