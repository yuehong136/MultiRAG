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

func TestCanvasVersionTransactionContext(t *testing.T) {
	s := scratch.New(t)
	if err := s.DB.AutoMigrate(&entity.User{}, &entity.UserTenant{}, &entity.Tenant{}, &entity.UserCanvas{}, &entity.UserCanvasVersion{}); err != nil {
		t.Fatal(err)
	}
	ctx, canvases, versions := t.Context(), dao.NewUserCanvasDAO(), dao.NewUserCanvasVersionDAO()
	owner, actor, id, link := s.Prefix+"owner", s.Prefix+"actor", s.Prefix+"canvas", s.Prefix+"link"
	for _, uid := range []string{owner, actor} {
		if err := s.DB.Create(&entity.User{ID: uid, Email: uid + "@example.invalid", Nickname: uid}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := s.DB.Create(&entity.Tenant{ID: owner}).Error; err != nil {
		t.Fatal(err)
	}
	if err := canvases.Create(ctx, s.DB, &entity.UserCanvas{ID: id, UserID: owner, Permission: "team", Tags: "initial"}); err != nil {
		t.Fatal(err)
	}
	verifyOutside := func() {
		t.Helper()
		var tag string
		var n int
		err := s.Read.QueryRowContext(ctx, "SELECT tags,(SELECT count(*) FROM t_ai_user_canvas_version WHERE user_canvas_id=$1) FROM t_ai_user_canvases WHERE id=$1", id).Scan(&tag, &n)
		if err != nil || n != 0 || tag != "initial" {
			t.Fatalf("outside: %q, %d versions: %v", tag, n, err)
		}
		if _, err := versions.AccessibleCanvas(ctx, s.DB, actor, id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("unexpected outside visibility: %v", err)
		}
	}
	opts := dao.SaveOrReplaceLatestVersionOptions{NewID: s.Prefix + "v1", UserCanvasID: id, DSL: entity.JSONMap{"input": "one"}, KeepUnpublished: 1}
	rollback := errors.New("rollback canvas and history")
	err := s.DB.Transaction(func(tx *gorm.DB) error {
		if err := dao.NewUserTenantDAO().Create(ctx, tx, &entity.UserTenant{ID: link, UserID: actor, TenantID: owner, Role: "normal", InvitedBy: owner}); err != nil {
			return err
		}
		if _, err := versions.LoadAccessibleCanvas(ctx, tx, actor, id); err != nil {
			return err
		}
		if _, err := versions.AccessibleCanvas(ctx, tx.Where("t_ai_user_canvases.id = ?", "excluded"), actor, id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("canvas filter lost: %v", err)
		}
		if err := canvases.UpdateTagsOwned(ctx, tx, owner, id, "draft"); err != nil {
			return err
		}
		tags, err := canvases.ListTags(ctx, tx, actor, "")
		if err != nil || tags["draft"] != 1 {
			t.Fatalf("visible tags %v: %v", tags, err)
		}
		if _, err := versions.SaveOrReplaceLatestTx(ctx, tx, opts); err != nil {
			return err
		}
		another := opts
		another.NewID, another.DSL = s.Prefix+"v2", entity.JSONMap{"input": "two"}
		if _, err := versions.SaveOrReplaceLatestTx(ctx, tx, another); err != nil {
			return err
		}
		rows, err := versions.ListByCanvasID(ctx, tx, id)
		if err != nil || len(rows) != 1 || rows[0].ID != another.NewID {
			t.Fatalf("version retention: %v, %v", rows, err)
		}
		row, err := versions.GetByCanvasID(ctx, tx, id, another.NewID)
		if err != nil || row.DSL["input"] != "two" {
			t.Fatalf("visible version: %v", err)
		}
		if err := dao.NewUserTenantDAO().Delete(ctx, tx, link); err != nil {
			return err
		}
		if _, err := versions.AccessibleCanvas(ctx, tx, actor, id); !errors.Is(err, gorm.ErrRecordNotFound) {
			t.Fatalf("membership revoked inside transaction: %v", err)
		}
		verifyOutside()
		return rollback
	})
	if !errors.Is(err, rollback) {
		t.Fatal(err)
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := versions.SaveOrReplaceLatestTx(canceled, s.DB, opts); !errors.Is(err, context.Canceled) {
		t.Fatalf("version write: %v", err)
	}
	if err := canvases.UpdateTagsOwned(canceled, s.DB, owner, id, "stale"); !errors.Is(err, context.Canceled) {
		t.Fatalf("tag write: %v", err)
	}
	if _, err := versions.AccessibleCanvas(canceled, s.DB, owner, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("access: %v", err)
	}
	verifyOutside()
}
