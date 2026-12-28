package service

import (
	"database/sql"
	"encoding/json"
	"errors"
	"net/url"
	"os"
	"strings"
	"testing"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

func TestChatChannelServiceRejectsInvalidInput(t *testing.T) {
	svc := NewChatChannelService()
	if svc.Insert(t.Context(), nil) == nil {
		t.Fatal("nil channel accepted")
	}
	if _, err := svc.GetByID(t.Context(), ""); err == nil {
		t.Fatal("empty ID accepted")
	}
	for _, name := range []string{"", "   ", strings.Repeat("测", 129)} {
		if _, err := svc.CreateChatChannel(t.Context(), "owner", name, "wecom", entity.JSONMap{}, nil); !errors.Is(err, ErrInvalidChannel) {
			t.Fatal("invalid channel name accepted")
		}
	}
}

// Use a dedicated PostgreSQL database created from api.db.db_models. SQLite
// cannot enforce the control plane's JSONB, foreign keys and row locks here.
func setupChatChannelServiceTestDB(t *testing.T) *sql.DB {
	t.Helper()
	path := os.Getenv("MULTIRAG_CHANNEL_TEST_CONFIG")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("registered channel PostgreSQL configuration required")
		}
		t.Skip("requires an isolated Python channel database")
	}
	var config struct{ DSN string }
	raw, err := os.ReadFile(path)
	if err != nil || json.Unmarshal(raw, &config) != nil {
		t.Fatal("invalid channel test configuration")
	}
	dsn, err := url.Parse(config.DSN)
	if err != nil || dsn.Scheme != "postgres" || dsn.Hostname() != "127.0.0.1" ||
		!strings.HasPrefix(dsn.Path, "/multirag_channel_test_") || dsn.Query().Get("search_path") != "usr_ai" {
		t.Fatal("expected a registered loopback channel test database")
	}
	db, err := gorm.Open(postgres.Open(config.DSN), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("channel test database unavailable")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	prev := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = prev; pool.Close() })
	reader, err := sql.Open("pgx", config.DSN)
	if err != nil {
		t.Fatal("open independent SQL connection")
	}
	t.Cleanup(func() { reader.Close() })
	return reader
}

func TestChatChannelServiceOnPythonSchema(t *testing.T) {
	reader := setupChatChannelServiceTestDB(t)
	t.Run("StandaloneWhatsApp", func(t *testing.T) { standaloneChannel(t, reader) })
	svc := NewChatChannelService()
	owner, outsider, member := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	first, second, foreign := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	exec := func(query string, args ...any) {
		t.Helper()
		if _, err := reader.ExecContext(t.Context(), query, args...); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		for _, q := range []string{
			"DELETE FROM t_ai_chat_channels WHERE tenant_id IN ($1,$2,$3)",
			"DELETE FROM t_ai_dialogs WHERE tenant_id IN ($1,$2,$3)",
			"DELETE FROM t_ai_user_tenants WHERE tenant_id IN ($1,$2,$3)",
			"DELETE FROM t_ai_tenants WHERE id IN ($1,$2,$3)",
		} {
			if _, err := reader.Exec(q, owner, outsider, member); err != nil {
				t.Error(err)
			}
		}
	})
	for _, id := range []string{owner, outsider, member} {
		exec(`INSERT INTO t_ai_user_tenants (id,user_id,tenant_id,invited_by,role,status) VALUES ($1,$2,$2,$2,'owner','1')`, utility.GenerateUUID(), id)
		exec(`INSERT INTO t_ai_tenants (id,llm_id,embd_id,asr_id,img2txt_id,parser_ids,credit,status)
			VALUES ($1,'model','model','model','model','',512,'1')`, id)
	}
	for id, tenant := range map[string]string{first: owner, second: owner, foreign: outsider} {
		exec(`INSERT INTO t_ai_dialogs
			(id,tenant_id,name,llm_id,llm_setting,prompt_type,prompt_config,similarity_threshold,vector_similarity_weight,top_n,top_k,do_refer,kb_ids,status)
			VALUES ($1,$2,'Assistant','model','{}','simple','{}',0.2,0.3,6,1024,'1','[]','1')`, id, tenant)
	}
	exec(`INSERT INTO t_ai_user_tenants (id,user_id,tenant_id,invited_by,role,status) VALUES ($1,$1,$2,$2,'normal','1')`, member, owner)
	row, err := svc.CreateChatChannel(t.Context(), owner, "bot-a", "wecom", entity.JSONMap{"locale": "zh"}, &first)
	if err != nil || row.ID == "" || row.Status != 0 || row.Generation != 1 || row.TenantID != owner || row.Name != "bot-a" || row.Channel != "wecom" {
		t.Fatalf("create or disabled default: %v", err)
	}
	list, err := svc.List(t.Context(), owner)
	if err != nil || len(list) != 1 || list[0].DialogName == nil || *list[0].DialogName != "Assistant" {
		t.Fatal("joined list", err)
	}
	got, code, err := svc.GetChatChannel(t.Context(), member, row.ID)
	if err != nil || code != common.CodeSuccess || got.ID != row.ID {
		t.Fatal("member read", code, err)
	}
	for _, actor := range []string{member, outsider} {
		if _, code, err := svc.UpdateChatChannel(t.Context(), actor, row.ID, map[string]any{"name": "forbidden"}); code != common.CodeAuthenticationError || !errors.Is(err, dao.ErrChannelAccess) {
			t.Fatal("unauthorized update", code, err)
		}
		if deleted, code, err := svc.DeleteChatChannel(t.Context(), actor, row.ID); deleted || code != common.CodeAuthenticationError || !errors.Is(err, dao.ErrChannelAccess) {
			t.Fatal("unauthorized delete", code, err)
		}
	}
	if _, code, err := svc.UpdateChatChannel(t.Context(), owner, row.ID, map[string]any{"name": "bad", "chat_id": foreign}); code != common.CodeAuthenticationError || !errors.Is(err, dao.ErrChannelAccess) {
		t.Fatal("foreign dialog accepted", code, err)
	}
	check := func(name, locale string, chatID *string) {
		t.Helper()
		var ok bool
		err := reader.QueryRowContext(t.Context(), `SELECT name=$2 AND config->>'locale'=$3 AND chat_id IS NOT DISTINCT FROM $4 AND status=0 AND generation=1
			FROM t_ai_chat_channels WHERE id=$1`, row.ID, name, locale, chatID).Scan(&ok)
		if err != nil || !ok {
			t.Fatal("independent SQL readback", err)
		}
	}
	check("bot-a", "zh", &first)
	updated, code, err := svc.UpdateChatChannel(t.Context(), owner, row.ID, map[string]any{"name": "bot-b", "config": map[string]any{"locale": "en"}, "chat_id": second})
	if err != nil || code != common.CodeSuccess || updated.Name != "bot-b" || updated.Config["locale"] != "en" || updated.ChatID == nil || *updated.ChatID != second {
		t.Fatal("update", code, err)
	}
	check("bot-b", "en", &second)
	if _, code, err := svc.UpdateChatChannel(t.Context(), owner, row.ID, map[string]any{"chat_id": nil}); code != common.CodeSuccess || err != nil {
		t.Fatal("unbind", code, err)
	}
	check("bot-b", "en", nil)
	// A secretless binding (including a QR-based provider) is still managed.
	bindingID := utility.GenerateUUID()
	exec(`INSERT INTO t_ai_channel_bindings (id,channel_id,target_type,target_id,generation)
		VALUES ($1,$2,'multirag.dialog',$3,7)`, bindingID, row.ID, second)
	if _, code, err := svc.GetChatChannel(t.Context(), member, row.ID); code != common.CodeAuthenticationError || !errors.Is(err, dao.ErrChannelAccess) {
		t.Fatal("member read a managed connection", code, err)
	}
	if _, code, err := svc.UpdateChatChannel(t.Context(), owner, row.ID, map[string]any{"name": "bypass"}); code != common.CodeAuthenticationError || !errors.Is(err, dao.ErrChannelAccess) {
		t.Fatal("managed update", code, err)
	}
	if deleted, code, err := svc.DeleteChatChannel(t.Context(), owner, row.ID); deleted || code != common.CodeAuthenticationError || !errors.Is(err, dao.ErrChannelAccess) {
		t.Fatal("managed delete", code, err)
	}
	check("bot-b", "en", nil)
	exec(`DELETE FROM t_ai_channel_bindings WHERE id=$1 AND generation=7`, bindingID)
	if deleted, code, err := svc.DeleteChatChannel(t.Context(), owner, row.ID); !deleted || code != common.CodeSuccess || err != nil {
		t.Fatal("delete", code, err)
	}
	if _, err := svc.GetByID(t.Context(), row.ID); !errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatal("deleted row still exists", err)
	}
}
