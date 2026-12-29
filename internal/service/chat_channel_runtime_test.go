package service

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net"
	"net/url"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/channels"
	"multirag/internal/channels/core"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

type runtimeProbe func(core.Account) core.Snapshot

func (p runtimeProbe) Snapshot(a core.Account) core.Snapshot { return p(a) }

// Only called inside TestChatChannelServiceOnPythonSchema, after its
// dedicated database and loopback guard have been verified. A private
// search path models a standalone install without changing Python tables.
func standaloneChannel(t *testing.T, reader *sql.DB) {
	t.Helper()
	ctx := t.Context()
	if accounts, err := dao.ChannelAccounts(ctx, dao.DB, ""); err != nil || len(accounts) != 0 {
		t.Fatal("managed schema must never be claimed", err)
	}
	schema := "whatsapp_" + strings.ReplaceAll(utility.GenerateUUID(), "-", "")
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := reader.ExecContext(ctx, q, args...); err != nil {
			t.Fatal(err)
		}
	}
	exec("CREATE SCHEMA " + schema)
	t.Cleanup(func() {
		if _, err := reader.Exec("DROP SCHEMA " + schema + " CASCADE"); err != nil {
			t.Error(err)
		}
	})
	var cfg struct{ DSN string }
	raw, err := os.ReadFile(os.Getenv("MULTIRAG_CHANNEL_TEST_CONFIG"))
	if err != nil || json.Unmarshal(raw, &cfg) != nil {
		t.Fatal("missing configuration")
	}
	dsn, err := url.Parse(cfg.DSN)
	if err != nil || dsn.Hostname() != "127.0.0.1" || !strings.HasPrefix(dsn.Path, "/multirag_channel_test_") {
		t.Fatal("missing loopback database")
	}
	query := dsn.Query()
	query.Set("search_path", schema)
	dsn.RawQuery = query.Encode()
	db, err := gorm.Open(postgres.Open(dsn.String()), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("cannot open standalone database")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = old; pool.Close() })
	if err := db.AutoMigrate(&entity.Chat{}, &entity.ChatChannel{}, &entity.ChatSession{}); err != nil {
		t.Fatal(err)
	}
	owner, dialogID := utility.GenerateUUID(), utility.GenerateUUID()
	for _, table := range []string{"t_ai_tenants", "t_ai_users"} {
		exec("CREATE TABLE " + schema + "." + table + "(id text PRIMARY KEY,status text)")
		exec("INSERT INTO "+schema+"."+table+" VALUES ($1,'1')", owner)
	}
	exec("CREATE TABLE " + schema + ".t_ai_user_tenants (user_id text,tenant_id text,status text,role text)")
	exec("INSERT INTO "+schema+".t_ai_user_tenants VALUES ($1,$1,'1','owner')", owner)
	status := "1"
	d := &entity.Chat{ID: dialogID, TenantID: owner, LLMID: "owner-model", LLMSetting: entity.JSONMap{}, PromptConfig: entity.JSONMap{}, KBIDs: entity.JSONSlice{}, Status: &status, DoRefer: "1"}
	if err := db.Create(d).Error; err != nil {
		t.Fatal(err)
	}
	service := NewChatChannelService()
	c, err := service.CreateChatChannel(ctx, owner, "peer", "whatsapp", entity.JSONMap{}, &dialogID)
	if err != nil {
		t.Fatal(err)
	}
	a := core.Account{Provider: "whatsapp", TenantID: owner, ChannelID: c.ID, DialogID: dialogID, Generation: 1, PrivateOnly: true}
	if err := dao.CurrentChannelAccount(ctx, db, a); err != nil {
		t.Fatal(err)
	}
	exec("INSERT INTO "+schema+`.t_ai_chat_channels (id,tenant_id,name,channel,config,chat_id,status,generation) VALUES ('invalid',$1,'bad','whatsapp','{"url":"ignored"}',$2,1,1)`, owner, dialogID)
	if accounts, err := dao.ChannelAccounts(ctx, db, ""); err != nil || len(accounts) != 1 || accounts[0] != a {
		t.Fatal("bad account poisoned reconciliation", err)
	}
	service.SetRuntime(runtimeProbe(func(scope core.Account) core.Snapshot {
		if scope != a {
			t.Fatal("unscoped pairing")
		}
		return core.Snapshot{Status: "qr", QR: "pairing-material", ExpiresAt: time.Now().Unix() + 10}
	}))
	if _, code, _ := service.ChannelStatus(ctx, "someone", c.ID, 1); code != common.CodeAuthenticationError {
		t.Fatal("cross tenant status")
	}
	if _, code, _ := service.ChannelStatus(ctx, owner, c.ID, 2); code != common.CodeDataError {
		t.Fatal("stale generation")
	}
	state, code, err := service.ChannelStatus(ctx, owner, c.ID, 0)
	if err != nil || code != common.CodeSuccess || state["qr_data_url"] != nil || state["status"] != "qr" {
		t.Fatal("invalid public status")
	}
	pair, _, err := service.ChannelStatus(ctx, owner, c.ID, 1)
	if err != nil || pair["qr_data_url"] != "pairing-material" {
		t.Fatal("authorized pairing failed", err)
	}
	session := NewChatSessionService()
	var calls atomic.Int32
	answer := func(_ context.Context, dlg *entity.Chat, history []map[string]any) (AnswerFrame, error) {
		calls.Add(1)
		if dlg.LLMID != "owner-model" || dlg.TenantID != owner || history[len(history)-1]["content"] != "question" {
			return AnswerFrame{}, errors.New("wrong dialog scope")
		}
		return AnswerFrame{Answer: "reply", Reference: answerReference(nil)}, nil
	}
	msg := core.Message{ID: "event", Kind: "message", Seq: 1, ChatID: "111@lid", SenderID: "111@lid", ChatType: "dm", Text: "question"}
	var sent atomic.Int32
	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			reply, err := session.answerChannel(ctx, a, msg, answer)
			if err != nil {
				t.Error(err)
			}
			if reply != "" {
				sent.Add(1)
			}
		}()
	}
	wg.Wait()
	if calls.Load() != 1 || sent.Load() != 1 {
		t.Fatal("duplicate delivery", calls.Load(), sent.Load())
	}
	for _, peer := range []string{"222@lid", "111@lid"} {
		msg.ChatID = peer
		msg.SenderID = peer
		if peer == "111@lid" {
			msg.ID = "second"
			msg.Seq++
		}
		if got, err := session.answerChannel(ctx, a, msg, answer); got != "reply" || err != nil {
			t.Fatal("chat continuation", err)
		}
	}
	check := func() {
		t.Helper()
		var total, answers int
		err := reader.QueryRowContext(ctx, "SELECT count(*),sum(jsonb_array_length(reference)) FROM "+schema+".t_ai_conversations WHERE user_id=$1", owner).Scan(&total, &answers)
		if err != nil || total != 2 || answers != 3 {
			t.Fatal("independent conversation readback", total, answers, err)
		}
	}
	check()
	msg.ID = "failed"
	sentinel := errors.New("model unavailable")
	if _, err := session.answerChannel(ctx, a, msg, func(context.Context, *entity.Chat, []map[string]any) (AnswerFrame, error) {
		return AnswerFrame{}, sentinel
	}); !errors.Is(err, sentinel) {
		t.Fatal("model failure masked")
	}
	check()
	if _, err := session.answerChannel(ctx, a, msg, func(context.Context, *entity.Chat, []map[string]any) (AnswerFrame, error) {
		if _, _, e := service.UpdateChatChannel(ctx, owner, c.ID, map[string]any{"status": 0}); e != nil {
			t.Fatal(e)
		}
		return AnswerFrame{Answer: "revoked"}, nil
	}); !errors.Is(err, dao.ErrChannelAccess) {
		t.Fatal("late result committed", err)
	}
	check()
	reenabled, _, err := service.UpdateChatChannel(ctx, owner, c.ID, map[string]any{"status": 1})
	if err != nil || reenabled.Generation != 3 {
		t.Fatal("rebind did not advance generation", err)
	}
	if err := dao.CurrentChannelAccount(ctx, db, a); !errors.Is(err, dao.ErrChannelAccess) {
		t.Fatal("old binding still valid")
	}
	a.Generation = 3
	if err := dao.CurrentChannelAccount(ctx, db, a); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ provider, chat, sender string }{
		{"telegram", "419", "419"}, {"discord", "419", "361"}, {"qqbot", "qqbot:c2c:419", "419"},
		{"dingtalk", "419", "361"}, {"wecom", "419", "361"}, {"feishu", "419", "361"}, {"line", "U419", "U419"},
	} {
		t.Run(tc.provider, func(t *testing.T) {
			bot, err := service.CreateChatChannel(ctx, owner, "bot", tc.provider, entity.JSONMap{}, &dialogID)
			if err != nil {
				t.Fatal(err)
			}
			scope := core.Account{Provider: tc.provider, TenantID: owner, ChannelID: bot.ID, DialogID: dialogID, Generation: 1, PrivateOnly: true}
			if err := dao.CurrentChannelAccount(ctx, db, scope); err != nil {
				t.Fatal(err)
			}
			wrong := scope
			wrong.TenantID = "elsewhere"
			if !errors.Is(dao.CurrentChannelAccount(ctx, db, wrong), dao.ErrChannelAccess) {
				t.Fatal("scope bypass")
			}
			if _, code, _ := service.ChannelStatus(ctx, owner, bot.ID, scope.Generation); code != common.CodeDataError {
				t.Fatal("bot paired")
			}
			if tc.provider == "wecom" || tc.provider == "line" {
				checkStandaloneBotLock(t, db, scope)
			}
			m := core.Message{ID: "event", Kind: "message", Seq: 1, ChatID: tc.chat, SenderID: tc.sender, ChatType: "dm", Text: "question"}
			before := calls.Load()
			if reply, err := session.answerChannel(ctx, scope, m, answer); reply != "reply" || err != nil {
				t.Fatal("delivery", err)
			}
			if reply, err := session.answerChannel(ctx, scope, m, answer); reply != "" || err != nil || calls.Load() != before+1 {
				t.Fatal("redelivery", err)
			}
			var count int
			id := channelID(scope.Key(), m.ChatID)
			if err := reader.QueryRowContext(ctx, "SELECT jsonb_array_length(message) FROM "+schema+".t_ai_conversations WHERE id=$1 AND user_id=$2 AND message->0->>'role'='assistant' AND message->1->>'role'='user' AND message->2->>'role'='assistant' AND message->2->>'content'='reply' AND message->2->>'id'=$3", id, owner, channelID(id, "event")).Scan(&count); err != nil || count != 3 {
				t.Fatal("committed turn", err, count)
			}
			m.ID = "new"
			if _, err := session.answerChannel(ctx, scope, m, func(context.Context, *entity.Chat, []map[string]any) (AnswerFrame, error) {
				if _, _, err := service.UpdateChatChannel(ctx, owner, bot.ID, map[string]any{"status": 0}); err != nil {
					t.Fatal(err)
				}
				return AnswerFrame{Answer: "late"}, nil
			}); !errors.Is(err, dao.ErrChannelAccess) {
				t.Fatal("late reply", err)
			}
			if err := reader.QueryRowContext(ctx, "SELECT jsonb_array_length(message) FROM "+schema+".t_ai_conversations WHERE id=$1 AND user_id=$2 AND message->0->>'role'='assistant' AND message->1->>'role'='user' AND message->2->>'role'='assistant' AND message->2->>'content'='reply' AND message->2->>'id'=$3", id, owner, channelID(id, "event")).Scan(&count); err != nil || count != 3 {
				t.Fatal("revoked turn committed", err, count)
			}
		})
	}
	exec("UPDATE " + schema + ".t_ai_user_tenants SET status='0'")
	if err := dao.CurrentChannelAccount(ctx, db, a); !errors.Is(err, dao.ErrChannelAccess) {
		t.Fatal("revoked owner allowed")
	}
	exec("CREATE TABLE " + schema + ".t_ai_channel_bindings(id text)")
	if _, err := dao.ChannelAccounts(ctx, db, ""); err == nil {
		t.Fatal("partial control schema ignored")
	}
}

// Use an ephemeral callback listener to exercise the actual startup and
// PostgreSQL fencing paths without a network call to a provider.
func checkStandaloneBotLock(t *testing.T, db *gorm.DB, scope core.Account) {
	t.Helper()
	cfg := map[string]any{"tenant_id": scope.TenantID, "dialog_id": scope.DialogID, "channel_id": scope.ChannelID,
		"provider": scope.Provider, "generation": scope.Generation, "credential": map[string]any{
			"connection_type": "webhook", "corp_id": "corp", "token": "local", "agent_id": 8, "secret": "example", "aes_key": strings.Repeat("A", 43), "webhook_port": 0,
		}}
	if scope.Provider == "line" {
		ln, err := net.Listen("tcp4", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		port := ln.Addr().(*net.TCPAddr).Port
		if err := ln.Close(); err != nil {
			t.Fatal(err)
		}
		cfg["credential"] = map[string]any{"channel_id": "test", "channel_secret": "local", "access_token": "example", "webhook_port": port}
	}
	raw, err := json.Marshal([]any{false, cfg})
	path := t.TempDir() + "/credentials.json"
	if err != nil || os.WriteFile(path, raw, 0600) != nil {
		t.Fatal("write credentials")
	}
	runtime, stop := channels.Start(t.Context(), db, "", "", path,
		func(_ context.Context, _ core.Account, _ core.Message) (string, error) {
			return "", errors.New("unexpected callback")
		})
	defer stop()
	until := time.Now().Add(5 * time.Second)
	for runtime.Snapshot(scope).Status != "connected" {
		if time.Now().After(until) {
			t.Fatal("callback startup", runtime.Snapshot(scope).Status)
		}
		time.Sleep(10 * time.Millisecond)
	}
	wrong := scope
	wrong.Generation++
	if runtime.Snapshot(wrong).Status != "waiting" {
		t.Fatal("server published into another binding")
	}
	canClaim := func() bool {
		var claimed bool
		if err := db.Raw("SELECT pg_try_advisory_xact_lock(hashtext('multirag:standalone:bots'),hashtext(current_schema()))").Scan(&claimed).Error; err != nil {
			t.Fatal(err)
		}
		return claimed
	}
	if canClaim() {
		t.Fatal("two leaders could claim standalone transports")
	}
	stop()
	if !canClaim() || runtime.Snapshot(scope).Status != "waiting" {
		t.Fatal("runtime did not release state or lock")
	}
}
