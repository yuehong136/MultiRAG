package dao

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/url"
	"os"
	"testing"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/entity"
)

func TestChatChannelDAOOnPythonSchema(t *testing.T) {
	path := os.Getenv("MULTIRAG_AFTER59_G_CHANNEL_CONFIG")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned channel PostgreSQL configuration required")
		}
		t.Skip("requires the Python Channel schema on owned PostgreSQL")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var cfg struct{ DSN string }
	if err := json.Unmarshal(raw, &cfg); err != nil {
		t.Fatal("invalid owned database configuration")
	}
	dsn, err := url.Parse(cfg.DSN)
	if err != nil || dsn.Hostname() != "127.0.0.1" || dsn.Path != "/multirag_after59_g_channels" || dsn.Query().Get("search_path") != "usr_ai" {
		t.Fatal("expected registered loopback Channel database")
	}
	db, err := gorm.Open(postgres.Open(cfg.DSN), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent), TranslateError: true})
	if err != nil {
		t.Fatal("open owned Channel database")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	previousDB := DB
	DB = db
	t.Cleanup(func() { DB = previousDB })
	read, err := sql.Open("pgx", cfg.DSN)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { read.Close() })
	ctx := t.Context()
	exec := func(statement string, args ...any) {
		t.Helper()
		if _, err := read.ExecContext(ctx, statement, args...); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		for _, statement := range []string{
			"DELETE FROM usr_ai.t_ai_channel_secrets WHERE channel_id='g-managed'",
			"DELETE FROM usr_ai.t_ai_chat_channels WHERE id IN ('g-a','g-b','g-cross','g-cross-denied','g-managed')",
			"DELETE FROM usr_ai.t_ai_dialogs WHERE id IN ('g-dialog-a','g-dialog-b')",
		} {
			if _, err := read.Exec(statement); err != nil {
				t.Error(err)
			}
		}
		var count int
		err := read.QueryRow("SELECT count(*) FROM usr_ai.t_ai_chat_channels WHERE id IN ('g-a','g-b','g-cross','g-cross-denied','g-managed')").Scan(&count)
		if err != nil || count != 0 {
			t.Error("channel fixture cleanup readback", count, err)
		}
	})
	exec(`INSERT INTO usr_ai.t_ai_dialogs
		(id,tenant_id,name,llm_id,llm_setting,prompt_type,prompt_config,similarity_threshold,vector_similarity_weight,top_n,top_k,do_refer,kb_ids,status)
		VALUES ('g-dialog-a','g-tenant-a','Owned dialog','owned','{}','simple','{}',0.2,0.3,6,1024,'1','[]','1'),
		       ('g-dialog-b','g-tenant-b','Foreign dialog','owned','{}','simple','{}',0.2,0.3,6,1024,'1','[]','1')`)
	stopped, cancel := context.WithCancel(ctx)
	cancel()
	if err := NewChatDAO().UpdateByID(stopped, db, "g-dialog-a", "g-tenant-a", map[string]any{"name": "canceled"}); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled rename: %v", err)
	}
	var preserved string
	if err := read.QueryRowContext(ctx, "SELECT name FROM usr_ai.t_ai_dialogs WHERE id='g-dialog-a'").Scan(&preserved); err != nil || preserved != "Owned dialog" {
		t.Fatalf("unexpected committed name: %q, %v", preserved, err)
	}
	// Simulate preexisting SQL rows including an invalid historical foreign dialog reference.
	exec(`INSERT INTO usr_ai.t_ai_chat_channels (id,tenant_id,name,channel,chat_id,create_time)
		VALUES ('g-cross','g-tenant-a','Historical','wecom','g-dialog-b',900),
		       ('g-managed','g-tenant-b','Managed','wecom','g-dialog-b',800)`)
	exec(`INSERT INTO usr_ai.t_ai_channel_secrets (id,channel_id,ciphertext,key_id) VALUES ('g-secret','g-managed','opaque fixture','fixture-key')`)
	access := NewChatChannel()
	dialogA, dialogB := "g-dialog-a", "g-dialog-b"
	firstCreated, secondCreated := int64(1000), int64(1100)
	row := &entity.ChatChannel{BaseModel: entity.BaseModel{CreateTime: &firstCreated}, ID: "g-a", TenantID: "g-tenant-a", Name: "Owned", Channel: "wecom", ChatID: &dialogA,
		Config: entity.JSONMap{"credential": map[string]any{"corp_id": "fixture-id"}}}
	if err := access.Create(t.Context(), DB, row); err != nil {
		t.Fatal(err)
	}
	b := &entity.ChatChannel{BaseModel: entity.BaseModel{CreateTime: &secondCreated}, ID: "g-b", TenantID: "g-tenant-a", Name: "Later", Channel: "wecom", Status: 1}
	if err := access.Create(t.Context(), DB, b); err != nil {
		t.Fatal(err)
	}
	if err := access.Create(t.Context(), DB, &entity.ChatChannel{ID: "g-cross-denied", TenantID: row.TenantID, Name: "bad", Channel: "wecom", ChatID: &dialogB}); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatal("foreign dialog creation", err)
	}
	if err := access.Create(t.Context(), DB, row); !errors.Is(err, gorm.ErrDuplicatedKey) {
		t.Fatal("duplicate primary key", err)
	}
	if _, err := access.GetByID(t.Context(), DB, row.ID, "g-tenant-b"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatal("foreign read", err)
	}
	if err := access.UpdateByID(t.Context(), DB, row.ID, "g-tenant-b", map[string]any{"name": "foreign update"}); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatal("foreign update", err)
	}
	if err := access.DeleteByID(t.Context(), DB, row.ID, "g-tenant-b"); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatal("foreign delete", err)
	}
	if err := access.UpdateByID(t.Context(), DB, row.ID, row.TenantID, map[string]any{"chat_id": dialogB}); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatal("foreign dialog update", err)
	}
	for _, fields := range []map[string]any{
		{"config": entity.JSONMap{"nested": []any{map[string]any{"bot_token": "fixture-only"}}}},
		{"tenant_id": "g-tenant-b"},
		{"status": 2},
	} {
		if err := access.UpdateByID(t.Context(), DB, row.ID, row.TenantID, fields); err == nil {
			t.Fatal("invalid update succeeded")
		}
	}
	if err := access.UpdateByID(t.Context(), DB, "g-managed", "g-tenant-b", map[string]any{"name": "bypass"}); err == nil {
		t.Fatal("managed update succeeded")
	}
	if err := access.DeleteByID(t.Context(), DB, "g-managed", "g-tenant-b"); err == nil {
		t.Fatal("managed delete succeeded")
	}
	var status, generation int
	var created, updated int64
	var name, kind, corpID string
	if err := read.QueryRowContext(ctx, `SELECT status,generation,create_time,update_time,name,pg_typeof(config)::text,config#>>'{credential,corp_id}'
		FROM usr_ai.t_ai_chat_channels WHERE id='g-a' AND tenant_id='g-tenant-a'`).
		Scan(&status, &generation, &created, &updated, &name, &kind, &corpID); err != nil ||
		status != 0 || generation != 1 || created <= 0 || updated < created || name != "Owned" || kind != "jsonb" || corpID != "fixture-id" {
		t.Fatal("disabled, public config, audit or non-mutation readback", err)
	}
	items, err := access.ListByTenantID(t.Context(), DB, "g-tenant-a")
	if err != nil || len(items) != 3 || items[0].ID != "g-b" || items[0].Status != 1 || items[1].ID != "g-a" ||
		items[1].DialogName == nil || *items[1].DialogName != "Owned dialog" || items[2].DialogName != nil {
		t.Fatal("list ownership, projection and order", items, err)
	}
	got, err := access.GetByID(t.Context(), DB, row.ID, row.TenantID)
	if err != nil || got.Status != 0 || got.ChatID == nil || *got.ChatID != dialogA {
		t.Fatal("tenant detail", err)
	}
	if err := access.UpdateByID(t.Context(), DB, "g-b", row.TenantID, map[string]any{"name": "Disabled", "status": 0, "config": map[string]any{"mode": "paused"}}); err != nil {
		t.Fatal(err)
	}
	if err := read.QueryRowContext(ctx, `SELECT name,status,config->>'mode',create_time,update_time FROM usr_ai.t_ai_chat_channels WHERE id='g-b'`).
		Scan(&name, &status, &kind, &created, &updated); err != nil || name != "Disabled" || status != 0 || kind != "paused" || updated <= created {
		t.Fatal("update SQL readback", name, status, kind, created, updated, err)
	}
	if err := access.DeleteByID(t.Context(), DB, row.ID, row.TenantID); err != nil {
		t.Fatal(err)
	}
	var count int
	if err := read.QueryRowContext(ctx, `SELECT count(*) FROM usr_ai.t_ai_chat_channels WHERE id IN ('g-a','g-cross-denied')`).Scan(&count); err != nil || count != 0 {
		t.Fatal("delete and failed-create SQL readback", count, err)
	}
	if err := read.QueryRowContext(ctx, `SELECT count(*) FROM usr_ai.t_ai_chat_channels c JOIN usr_ai.t_ai_channel_secrets s ON s.channel_id=c.id WHERE c.id='g-managed' AND c.name='Managed'`).Scan(&count); err != nil || count != 1 {
		t.Fatal("managed credentials and row changed", count, err)
	}
}

func TestChatChannelConfigRejectsCredentials(t *testing.T) {
	for _, key := range []string{"secret", "corp_secret", "CALLBACK_TOKEN", "aes_key", "app_secret", "client_secret", "bot_token", "channel_secret", "access_token", "Authorization", "cookie", "Password", "apiKey", "credential", "qr_data_url", "pairing"} {
		input := entity.JSONMap{"nested": []any{[]any{map[string]any{key: "sensitive"}}}}
		if _, err := publicChannelConfig(input); !errors.Is(err, ErrChannelConfig) {
			t.Errorf("accepted credential field %q", key)
		}
	}
	if _, err := publicChannelConfig(entity.JSONMap{"credential": map[string]any{"app_id": "public"}, "keywords": []any{"one"}}); err != nil {
		t.Fatal("rejected public settings", err)
	}
}
