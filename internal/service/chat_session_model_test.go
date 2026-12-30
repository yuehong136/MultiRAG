package service

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// Uses an owned PostgreSQL database and an actual HTTP provider. Opt-in has no business DB fallback.
func TestChatSessionScratchPostgres(t *testing.T) {
	dsn := os.Getenv("MULTIRAG_GO_MODELS_DSN")
	if dsn == "" {
		t.Skip("requires an owned chat-session scratch database")
	}
	u, err := url.Parse(dsn)
	if err != nil || !strings.HasPrefix(strings.TrimPrefix(u.Path, "/"), "multirag_go_models_") {
		t.Fatal("scratch DB not owned")
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("connect scratch DB failed")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	oldDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = oldDB })
	if err := db.AutoMigrate(&entity.API4Conversation{}, &entity.Chat{}, &entity.ChatSession{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}, &entity.Tenant{}, &entity.User{}, &entity.UserTenant{}); err != nil {
		t.Fatal(err)
	}
	readback, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("independent readback failed")
	}
	defer readback.Close()
	manager, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	var requests atomic.Int32
	var reasoningOnly atomic.Bool
	fixture := registeredModelServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		if r.URL.Path != "/fixture/chat/completions" || r.Header.Get("Authorization") != "Bearer session-fixture-key" {
			t.Errorf("bad endpoint/credential %s", r.URL.Path)
		}
		var body struct {
			Model       string
			Messages    []map[string]string
			Stream      bool
			Thinking    map[string]string
			Temperature float64
			TopP        float64  `json:"top_p"`
			MaxTokens   int      `json:"max_tokens"`
			Stop        []string `json:"stop"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		if len(body.Messages) > 0 && strings.HasPrefix(body.Messages[len(body.Messages)-1]["content"], "merge-") {
			if !body.Stream || len(body.Messages) != 4 || body.Messages[2]["content"] != "shared answer" || body.Messages[0]["content"] != "rules" {
				t.Errorf("shared history %#v", body.Messages)
			}
			q := body.Messages[len(body.Messages)-1]["content"]
			fmt.Fprintf(w, `data: {"choices":[{"delta":{"content":"%s answer"}}]}`+"\n\ndata: [DONE]\n\n", q)
			return
		}
		if len(body.Messages) > 0 && body.Messages[len(body.Messages)-1]["content"] == "shared question" {
			if !reflect.DeepEqual(body.Messages, []map[string]string{{"role": "system", "content": "rules"}, {"role": "user", "content": "shared question"}}) || body.Model != "kimi-k2.5" {
				t.Errorf("unexpected shared history %v", body.Messages)
			}
			if body.Stream {
				fmt.Fprint(w, `data: {"choices":[{"delta":{"content":"shared answer"}}]}`+"\n\ndata: [DONE]\n\n")
			} else {
				fmt.Fprint(w, `{"choices":[{"message":{"content":"shared answer"}}]}`)
			}
			return
		}
		want := []map[string]string{{"role": "system", "content": "rules"}, {"role": "user", "content": "old"}, {"role": "assistant", "content": "previous"}, {"role": "user", "content": "question"}}
		if !reflect.DeepEqual(body.Messages, want) || body.Model != "kimi-k2.5" || body.Temperature != 0 || body.TopP != 0.8 {
			t.Errorf("history/settings lost %#v", body)
		}
		if body.Thinking["type"] != "disabled" {
			t.Errorf("explicit thinking false lost %#v", body)
		}
		wantMaxTokens, wantStop := 128, []string{"END", "DONE"}
		if body.Stream {
			wantMaxTokens, wantStop = 256, []string{"stored"}
		}
		if body.MaxTokens != wantMaxTokens || !reflect.DeepEqual(body.Stop, wantStop) {
			t.Errorf("JSON generation settings lost: max_tokens=%d stop=%v", body.MaxTokens, body.Stop)
		}
		if body.Stream && reasoningOnly.Load() {
			fmt.Fprint(w, `data: {"choices":[{"delta":{"reasoning_content":"thought"}}]}`+"\n\ndata: [DONE]\n\n")
			return
		}
		if body.Stream {
			fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"reasoning_content\":\"reason\",\"content\":\"part\"}}]}\n\ndata: {\"choices\":[{\"delta\":{\"content\":\" two\"}}]}\n\ndata: [DONE]\n\n")
		} else {
			fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}]}`)
		}
	}))
	defer fixture.Close()
	provider := manager.FindProvider("Moonshot")
	provider.URL["fixture"] = fixture.URL + "/fixture"
	// Instance binding constructs a fresh scoped driver rather than mutating this shared driver.
	if err := db.Create(&entity.TenantModelProvider{ID: "session-provider", TenantID: "session-tenant", ProviderName: "Moonshot"}).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.TenantModelInstance{ID: "session-instance", ProviderID: "session-provider", InstanceName: "fixture", APIKey: "session-fixture-key", Extra: `{"region":"fixture"}`}).Error; err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, id := range []string{"session-tenant", "session-user"} {
		if err := db.Create(&entity.User{ID: id, Email: id + "@session.invalid", Nickname: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := db.Create(&entity.UserTenant{ID: "session-membership", UserID: "session-user", TenantID: "session-tenant", Role: "normal", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	actor := "session-user"

	name := "kimi-k2.5@fixture@Moonshot"
	if err := db.Create(&entity.Tenant{ID: "session-tenant", LLMID: name, Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.Chat{ID: "session-dialog", Status: &active, TenantID: "session-tenant", LLMID: name, LLMSetting: entity.JSONMap{"temperature": 0.7, "top_p": 0.8, "thinking": true, "max_tokens": 256, "stop": []string{"stored"}}, PromptConfig: entity.JSONMap{"system": "rules"}, KBIDs: entity.JSONSlice{}}).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"sync-session", "stream-session", "embedded-session", "failed-session"} {
		if err := db.Create(&entity.ChatSession{ID: id, DialogID: "session-dialog", UserID: &actor, Message: json.RawMessage(`{"messages":[]}`), Reference: json.RawMessage(`[]`)}).Error; err != nil {
			t.Fatal(err)
		}
	}
	svc := NewChatSessionService()
	svc.modelProviderService.providerManager = manager
	t.Run("shared session handshake", func(t *testing.T) {
		bot := NewBotService(nil, svc)
		for i, tc := range []struct {
			prologue, question string
			stream             bool
		}{{"欢迎", "", true}, {"", "initial text", true}, {"Hello", "initial text", false}} {
			dialogID := fmt.Sprintf("shared-%d", i)
			chat := &entity.Chat{ID: dialogID, TenantID: "session-tenant", Status: &active, LLMID: name, LLMSetting: entity.JSONMap{}, PromptConfig: entity.JSONMap{"system": "rules", "prologue": tc.prologue}, KBIDs: entity.JSONSlice{}}
			if err := db.Create(chat).Error; err != nil {
				t.Fatal(err)
			}
			before := requests.Load()
			collect := func(req ChatbotCompletionRequest) []ChatbotSSEFrame {
				t.Helper()
				var frames []ChatbotSSEFrame
				result, code, err := bot.ChatbotCompletion(t.Context(), chat.TenantID, dialogID, req, func(frame ChatbotSSEFrame) error {
					if frame.Final || frame.MessageID == "" || len(frame.Reference) > 0 {
						t.Fatalf("invalid intermediate %+v", frame)
					}
					frames = append(frames, frame)
					return nil
				})
				if code != 0 || err != nil || result.SessionID == "" || result.Err != nil {
					t.Fatalf("shared frames %#v %v %v", result, code, err)
				}
				if req.SessionID == "" {
					if result.Final || result.MessageID != "" || len(frames) != 0 {
						t.Fatalf("unexpected handshake %+v", result)
					}
				} else if !result.Final || result.MessageID == "" || req.Stream && (result.Data != "" || len(frames) != 1 || frames[0].MessageID != result.MessageID) {
					t.Fatalf("wrong continuation %+v %+v", frames, result)
				}
				return append(frames, result)
			}
			frames := collect(ChatbotCompletionRequest{Question: tc.question, Stream: tc.stream})
			if frames[0].Data != tc.prologue || requests.Load() != before {
				t.Fatalf("handshake called provider or lost prologue: %#v", frames)
			}
			sid := frames[0].SessionID
			check := func(round int) {
				t.Helper()
				var raw []byte
				if err := readback.QueryRow(`SELECT message FROM t_ai_api4conversations WHERE id=$1 AND user_id=$2 AND dialog_id=$3 AND source='dialog' AND round=$4`, sid, chat.TenantID, dialogID, round).Scan(&raw); err != nil {
					t.Fatal(err)
				}
				msgs, err := parseMessages(raw)
				if err != nil || len(msgs) != 1+round*2 || msgs[0]["role"] != "assistant" || msgs[0]["content"] != tc.prologue {
					t.Fatalf("saved shared history %s %v", raw, err)
				}
				if round == 1 && (msgs[1]["content"] != "shared question" || msgs[2]["content"] != "shared answer") {
					t.Fatalf("saved turn %s", raw)
				}
			}
			check(0)
			for _, args := range [][3]string{{"session-user", dialogID, "shared question"}, {chat.TenantID, "session-dialog", "shared question"}, {chat.TenantID, dialogID, "  "}} {
				if _, _, err := bot.ChatbotCompletion(t.Context(), args[0], args[1], ChatbotCompletionRequest{SessionID: sid, Question: args[2]}, nil); err == nil {
					t.Fatal("accepted invalid session or blank question")
				}
			}
			check(0)
			frames = collect(ChatbotCompletionRequest{SessionID: sid, Question: "shared question", Stream: tc.stream})
			if frames[0].SessionID != sid || frames[0].Data != "shared answer" || requests.Load() != before+1 {
				t.Fatalf("shared continuation %#v", frames)
			}
			check(1)
			if i != 0 {
				continue
			}
			for _, bad := range []string{"", "a,,b", "a, ", " "} {
				if _, _, err := bot.ChatbotCompletion(t.Context(), chat.TenantID, dialogID, ChatbotCompletionRequest{SessionID: sid, Question: "denied", DocIDs: &bad}, nil); err == nil {
					t.Fatal("empty document filter broadened")
				}
			}
			run := func(ctx context.Context, q string, send func(ChatbotSSEFrame) error) (ChatbotSSEFrame, error) {
				f, _, err := bot.ChatbotCompletion(ctx, chat.TenantID, dialogID, ChatbotCompletionRequest{SessionID: sid, Question: q, Stream: true}, send)
				return f, err
			}
			ctx, cancel := context.WithTimeout(t.Context(), 12*time.Second)
			defer cancel()
			if _, err := run(ctx, "merge-failed", func(ChatbotSSEFrame) error { return errors.New("write failed") }); err == nil {
				t.Fatal("failed write committed")
			}
			child, stop := context.WithCancel(ctx)
			defer stop()
			if _, err := run(child, "merge-cancelled", func(ChatbotSSEFrame) error { stop(); return nil }); err == nil {
				t.Fatal("cancelled writer committed")
			}
			check(1)
			for _, change := range []struct {
				row      any
				id       string
				key      string
				oldValue string
				bad      string
			}{
				{&entity.API4Conversation{}, sid, "source", "dialog", "agent"},
				{&entity.API4Conversation{}, sid, "user_id", chat.TenantID, "foreign"},
				{&entity.API4Conversation{}, sid, "dialog_id", dialogID, "other"},
				{&entity.Chat{}, dialogID, "status", "1", "0"},
				{&entity.Tenant{}, chat.TenantID, "status", "1", "0"},
			} {
				var revoked bool
				if _, err := run(ctx, "merge-revoked", func(ChatbotSSEFrame) error {
					if err := db.Model(change.row).Where("id=?", change.id).Update(change.key, change.bad).Error; err != nil {
						return err
					}
					revoked = true
					return nil
				}); err == nil || !revoked {
					t.Fatalf("unguarded %s", change.key)
				}
				if err := db.Model(change.row).Where("id=?", change.id).Update(change.key, change.oldValue).Error; err != nil {
					t.Fatal(err)
				}
				check(1)
			}
			arrived := make(chan struct{})
			release := make(chan struct{})
			type outcome struct {
				frame ChatbotSSEFrame
				err   error
			}
			delayed := make(chan outcome, 1)
			go func() {
				f, err := run(ctx, "merge-last", func(frame ChatbotSSEFrame) error {
					close(arrived)
					select {
					case <-release:
						return nil
					case <-ctx.Done():
						return ctx.Err()
					}
				})
				delayed <- outcome{f, err}
			}()
			select {
			case <-arrived:
			case <-ctx.Done():
				t.Fatal("no first delta")
			}
			first, err := run(ctx, "merge-first", func(frame ChatbotSSEFrame) error { return nil })
			close(release)
			last := <-delayed
			if err != nil || last.err != nil || !first.Final || !last.frame.Final || first.MessageID == last.frame.MessageID {
				t.Fatalf("concurrent requests %v %v", err, last.err)
			}
			var raw, refs []byte
			if err := readback.QueryRow(`SELECT message,reference FROM t_ai_api4conversations WHERE id=$1 AND round=3`, sid).Scan(&raw, &refs); err != nil {
				t.Fatal(err)
			}
			turns, err := parseMessages(raw)
			refList, refErr := parseReferenceList(refs)
			if err != nil || refErr != nil || len(turns) != 7 || len(refList) != 3 || turns[0]["content"] != tc.prologue {
				t.Fatalf("lost concurrent turns %s %s", raw, refs)
			}
			for n, id := range []string{frames[0].MessageID, first.MessageID, last.frame.MessageID} {
				q, a := turns[n*2+1], turns[n*2+2]
				if q["id"] != id || a["id"] != id || q["created_at"] == nil || a["created_at"] == nil || q["content"] != []string{"shared question", "merge-first", "merge-last"}[n] || a["content"] != []string{"shared answer", "merge-first answer", "merge-last answer"}[n] {
					t.Fatal("detached turn", q, a)
				}
			}

		}
	})
	messages := []map[string]interface{}{{"role": "user", "content": "old"}, {"role": "assistant", "content": "previous"}, {"role": "user", "content": "question", "id": "msg"}}
	config := map[string]interface{}{"thinking": false, "temperature": 0.0, "stream": false}
	if err := json.Unmarshal([]byte(`{"max_tokens":128,"stop":["END","DONE"]}`), &config); err != nil {
		t.Fatal(err)
	}
	t.Run("ephemeral-chat-requires-isolated-messages", func(t *testing.T) {
		before := requests.Load()
		for _, input := range []struct {
			id       string
			messages []map[string]any
		}{{"", nil}, {"sync-session", messages}} {
			_, err := svc.ChatCompletions(context.Background(), "session-tenant", "session-dialog", input.id, input.messages, "", nil, "", config, false, false, false, nil)
			if err != ErrRetrievalArgument || requests.Load() != before {
				t.Fatalf("invalid comparison reached provider: %v", err)
			}
		}
	})
	result, err := svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "sync-session", messages, "", nil, "", config, true, true, false, nil)
	if err != nil || result["answer"] != "answer" {
		t.Fatalf("completion %#v %v", result, err)
	}
	readStored := func(id string) string {
		t.Helper()
		var raw string
		if err := readback.QueryRow(`SELECT message::text FROM t_ai_conversations WHERE id=$1`, id).Scan(&raw); err != nil {
			t.Fatal(err)
		}
		return raw
	}
	var stored []map[string]interface{}
	if err := json.Unmarshal([]byte(readStored("sync-session")), &stored); err != nil {
		t.Fatal(err)
	}
	if len(stored) != 4 || stored[3]["content"] != "answer" || stored[3]["role"] != "assistant" {
		t.Fatalf("persisted=%#v", stored)
	}
	var frames []string
	streamConfig := map[string]interface{}{"thinking": false, "temperature": 0.0, "stream": true}
	_, err = svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "stream-session", messages, "", nil, "", streamConfig, true, true, false, func(data string) error { frames = append(frames, data); return nil })
	// REST separates think markers, reasoning text and visible answer deltas.
	if err != nil || len(frames) != 7 || frames[6] != `data: {"code":0,"data":true,"message":""}`+"\n\n" {
		t.Fatal(err, frames)
	}
	for i, want := range []string{"", "reason", "", "part", " two", "part two"} {
		var event struct{ Data map[string]any }
		if err := json.Unmarshal([]byte(strings.TrimPrefix(frames[i], "data: ")), &event); err != nil {
			t.Fatal(err)
		}
		data := event.Data
		if data["session_id"] != "stream-session" || data["chat_id"] != "session-dialog" || data["id"] != "msg" || data["answer"] != want || data["final"] != (i == 5) || (data["start_to_think"] == true) != (i == 0) || (data["end_to_think"] == true) != (i == 2) || (i == 5 && data["reasoning_content"] != "reason") || !reflect.DeepEqual(data["reference"], map[string]any{"chunks": []any{}, "doc_aggs": []any{}}) {
			t.Fatalf("unexpected frame %d: %#v", i, data)
		}
	}
	if !strings.Contains(readStored("stream-session"), "part two") {
		t.Fatal("stream answer missing from SQL")
	}
	for id, want := range map[string]string{"sync-session": "answer", "stream-session": "part two"} {
		payload, code, err := svc.GetSession(t.Context(), "session-tenant", "session-dialog", id)
		if err != nil || code != 0 || len(payload.Messages) != 4 || payload.Messages[3]["content"] != want || payload.Messages[3]["id"] != "msg" || payload.Messages[3]["created_at"] == nil || len(payload.Reference) != 2 || !reflect.DeepEqual(payload.Reference[0], payload.Reference[1]) {
			t.Fatal("reopened conversation", id, payload, code, err)
		}
	}
	before := readStored("embedded-session")
	if _, err := svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "embedded-session", messages, "", nil, name, config, true, true, false, nil); err != nil {
		t.Fatal(err)
	}
	if readStored("embedded-session") == before || !strings.Contains(readStored("embedded-session"), "answer") {
		t.Fatal("model override lost the session answer")
	}
	t.Run("owner scoped model ID override", func(t *testing.T) {
		const modelID = "3d2d824e7e5d11f1a845455b140cef90"
		const instance = "alternate-instance"
		var calls atomic.Int32
		alternate := registeredModelServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			var body struct {
				Model  string
				Stream bool
			}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Model != "kimi-k2.5" || r.URL.Path != "/alternate/chat/completions" || r.Header.Get("Authorization") != "Bearer alternate-key" {
				t.Error("wrong model instance or authentication")
			}
			if body.Stream {
				fmt.Fprint(w, `data: {"choices":[{"delta":{"content":"alternate stream"}}]}`+"\n\ndata: [DONE]\n\n")
			} else {
				fmt.Fprint(w, `{"choices":[{"message":{"content":"alternate answer"}}]}`)
			}
		}))
		defer alternate.Close()
		provider.URL["alternate"] = alternate.URL + "/alternate"
		if err := db.Create(&entity.TenantModelInstance{ID: instance, ProviderID: "session-provider", InstanceName: "alternate", APIKey: "alternate-key", Extra: `{"region":"alternate"}`}).Error; err != nil {
			t.Fatal(err)
		}
		if err := db.Create(&entity.TenantModel{ID: modelID, InstanceID: instance, ProviderID: "session-provider", ModelName: "kimi-k2.5", ModelType: int(entity.ModelTypeChat)}).Error; err != nil {
			t.Fatal(err)
		}
		defaultCalls := requests.Load()
		var seen []string
		for _, stream := range []bool{false, true} {
			var sender func(string) error
			want := "alternate answer"
			if stream {
				want = "alternate stream"
				sender = func(frame string) error { seen = append(seen, frame); return nil }
			}
			_, err := svc.ChatCompletions(t.Context(), actor, "session-dialog", "embedded-session", messages, "", nil, modelID, map[string]any{"stream": stream}, true, true, false, sender)
			if err != nil || !strings.Contains(readStored("embedded-session"), want) {
				t.Fatalf("model ID override stream=%t err=%v", stream, err)
			}
		}
		if len(seen) == 0 || !strings.Contains(seen[len(seen)-1], `"data":true`) || strings.Contains(strings.Join(seen, ""), "[DONE]") {
			t.Fatalf("invalid stream terminal %v", seen)
		}
		before := readStored("embedded-session")
		if calls.Load() != 2 {
			t.Fatal("unexpected number of persisted override calls")
		}
		sessionCount := func() int {
			t.Helper()
			var count int
			if err := readback.QueryRow(`SELECT COUNT(*) FROM t_ai_conversations WHERE dialog_id=$1`, "session-dialog").Scan(&count); err != nil {
				t.Fatal(err)
			}
			return count
		}
		originalCount := sessionCount()
		// Creating an ephemeral turn requires both active owner membership
		// and ownership. The shared session user cannot open a new turn.
		if err := db.Create(&entity.UserTenant{ID: "session-owner", UserID: "session-tenant", TenantID: "session-tenant", Role: "owner", Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if _, err := svc.ChatCompletions(t.Context(), "session-tenant", "session-dialog", "", nil, "question only", nil, modelID, config, false, false, false, nil); err != ErrRetrievalArgument || calls.Load() != 2 || sessionCount() != originalCount {
			t.Fatal("temporary comparison without explicit messages reached the model or created a session")
		}
		if _, err := svc.ChatCompletions(t.Context(), actor, "session-dialog", "", messages, "", nil, modelID, config, false, false, false, nil); err != ErrChatSessionAccessDenied || calls.Load() != 2 {
			t.Fatal("temporary comparison bypassed dialog ownership")
		}
		for _, stream := range []bool{false, true} {
			var frames []string
			var sender func(string) error
			if stream {
				sender = func(frame string) error { frames = append(frames, frame); return nil }
			}
			answer, err := svc.ChatCompletions(t.Context(), "session-tenant", "session-dialog", "", messages, "", nil, modelID, map[string]any{"stream": stream}, false, false, false, sender)
			if err != nil {
				t.Fatal(err)
			}
			if stream {
				raw := strings.Join(frames, "")
				if len(frames) == 0 || !strings.Contains(raw, "alternate stream") || !strings.Contains(raw, `"session_id":""`) || !strings.Contains(frames[len(frames)-1], `"data":true`) {
					t.Fatal("invalid temporary override stream")
				}
			} else if answer["answer"] != "alternate answer" || answer["session_id"] != "" {
				t.Fatal("temporary comparison used the wrong model or advertised a session")
			}
			if readStored("embedded-session") != before || sessionCount() != originalCount || requests.Load() != defaultCalls {
				t.Fatal("comparison used the default provider or wrote history")
			}
		}
		for _, change := range []map[string]any{{"status": "disabled"}, {"status": "active", "model_type": int(entity.ModelTypeEmbedding)}, {"model_type": int(entity.ModelTypeChat), "provider_id": "foreign-provider"}} {
			if err := db.Model(&entity.TenantModel{}).Where("id=?", modelID).Updates(change).Error; err != nil {
				t.Fatal(err)
			}
			if _, err := svc.ChatCompletions(t.Context(), actor, "session-dialog", "embedded-session", messages, "", nil, modelID, config, true, true, false, nil); err == nil {
				t.Fatal("invalid binding accepted", change)
			}
			if _, err := svc.ChatCompletions(t.Context(), "session-tenant", "session-dialog", "", messages, "", nil, modelID, config, false, false, false, nil); err == nil {
				t.Fatal("comparison accepted an invalid model binding", change)
			}
		}
		if calls.Load() != 4 || requests.Load() != defaultCalls || readStored("embedded-session") != before || sessionCount() != originalCount {
			t.Fatal("override leaked or failed generation persisted")
		}
		var saved string
		if err := readback.QueryRow(`SELECT llm_id FROM t_ai_dialogs WHERE id='session-dialog' AND tenant_llm_id IS NULL`).Scan(&saved); err != nil || saved != name {
			t.Fatalf("saved default changed %q: %v", saved, err)
		}
	})
	if messages[len(messages)-1]["role"] != "user" || len(messages) != 3 {
		t.Fatal("caller input mutated")
	}
	wantErr := errors.New("sender failed")
	before = readStored("failed-session")
	_, err = svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "failed-session", messages, "", nil, "", streamConfig, true, true, false, func(string) error { return wantErr })
	if !errors.Is(err, wantErr) {
		t.Fatalf("sender error=%v", err)
	}
	if readStored("failed-session") != before {
		t.Fatal("failed stream changed session")
	}
	reasoningOnly.Store(true)
	frames = nil
	_, err = svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "failed-session", messages, "", nil, "", streamConfig, true, true, false, func(frame string) error { frames = append(frames, frame); return nil })
	if err == nil || len(frames) != 3 || !strings.Contains(frames[0], `"start_to_think":true`) || !strings.Contains(frames[1], `"answer":"thought"`) || !strings.Contains(frames[2], `"end_to_think":true`) || readStored("failed-session") != before {
		t.Fatal("unbalanced or persisted reasoning-only stream", err, frames)
	}
	reasoningOnly.Store(false)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	count := requests.Load()
	if _, err := svc.ChatCompletions(ctx, "session-user", "session-dialog", "failed-session", messages, "", nil, "", config, true, true, false, nil); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancellation=%v", err)
	}
	if requests.Load() != count {
		t.Fatal("cancelled completion contacted provider")
	}
	if _, err := svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "failed-session", messages, "", nil, "kimi-k2.5@fixture@Other", config, true, true, false, nil); err == nil {
		t.Fatal("foreign provider silently accepted")
	}
	if err := db.Create(&entity.TenantModel{ID: "session-disabled", ProviderID: "session-provider", InstanceID: "session-instance", ModelName: "kimi-k2.5", ModelType: int(entity.ModelTypeChat), Status: "disabled"}).Error; err != nil {
		t.Fatal(err)
	}
	if _, err := svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "failed-session", messages, "", nil, "", config, true, true, false, nil); err == nil {
		t.Fatal("disabled model accepted")
	}
	if requests.Load() != count {
		t.Fatal("disabled model reached provider")
	}
	// A DB write failure after model success cannot produce a successful terminal frame.
	if err := db.Delete(&entity.TenantModel{}, "id = ?", "session-disabled").Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Exec(`CREATE FUNCTION session_reject_write() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'owned write failure'; END; $$`).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Exec(`CREATE TRIGGER session_reject_write BEFORE UPDATE ON t_ai_conversations FOR EACH ROW EXECUTE FUNCTION session_reject_write()`).Error; err != nil {
		t.Fatal(err)
	}
	frames = nil
	_, err = svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "failed-session", messages, "", nil, "", streamConfig, true, true, false, func(data string) error { frames = append(frames, data); return nil })
	if err == nil || !strings.Contains(err.Error(), "owned write failure") || len(frames) == 0 || strings.Contains(frames[len(frames)-1], `"data":true`) || readStored("failed-session") != before {
		t.Fatalf("write failure falsely succeeded: %v %#v", err, frames)
	}
	if err := db.Exec(`DROP TRIGGER session_reject_write ON t_ai_conversations`).Error; err != nil {
		t.Fatal(err)
	}
	// Capability mismatch stays an explicit failure without model-name heuristics.
	provider.Models = append(provider.Models, &models.Model{Name: "vision-only", ModelTypes: []string{"image2text"}})
	if _, err := svc.modelProviderService.GetChatModel(t.Context(), "session-tenant", "vision-only@fixture@Moonshot"); err != nil {
		t.Fatalf("vision chat capability rejected: %v", err)
	}
	if _, err := svc.modelProviderService.GetEmbeddingModel(t.Context(), "session-tenant", "vision-only@fixture@Moonshot"); err == nil {
		t.Fatal("vision capability accepted for embeddings")
	}
	if model, err := svc.modelProviderService.GetChatModel(t.Context(), "session-tenant", ""); err != nil || model.ModelConfig.Thinking == nil || !*model.ModelConfig.Thinking {
		t.Fatalf("default model/thinking %v %v", model, err)
	}

	// Verify array content survives provider transport and independent persisted readback.
	imageParts := []interface{}{map[string]interface{}{"type": "text", "text": "describe"}, map[string]interface{}{"type": "image_url", "image_url": map[string]interface{}{"url": "https://example.com/image.png"}}}
	imageHistory := []map[string]interface{}{{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "previous", "reasoning_content": "old reasoning"}, {"role": "user", "content": imageParts, "id": "image-msg"}}
	var imageCalls atomic.Int32
	imageProvider := registeredModelServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		imageCalls.Add(1)
		var body struct {
			Messages []models.Message
			Stream   bool
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if len(body.Messages) != 4 || body.Messages[0].Content != "rules" || body.Messages[2].ReasoningContent == nil || *body.Messages[2].ReasoningContent != "old reasoning" || !reflect.DeepEqual(body.Messages[3].Content, imageParts) {
			t.Fatalf("image history lost %#v", body)
		}
		if body.Stream && imageCalls.Load() == 3 {
			fmt.Fprint(w, `data: {"choices":[{"delta":{"content":"vision stream"}}]}`+"\n\ndata: [DONE]\n\n")
			return
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"image answer","reasoning_content":"image thought"}}]}`)
	}))
	defer imageProvider.Close()
	provider.URL["fixture"] = imageProvider.URL
	result, err = svc.ChatCompletions(context.Background(), "session-user", "session-dialog", "sync-session", imageHistory, "", nil, "", config, true, true, false, nil)
	if err != nil || result["answer"] != "image answer" {
		t.Fatalf("image completion %v %v", result, err)
	}
	if err := json.Unmarshal([]byte(readStored("sync-session")), &stored); err != nil {
		t.Fatal(err)
	}
	if len(stored) != 4 || !reflect.DeepEqual(stored[2]["content"], imageParts) || stored[1]["reasoning_content"] != "old reasoning" || stored[3]["content"] != "image answer" {
		t.Fatalf("image persistence lost %#v", stored)
	}
	before = readStored("sync-session")
	// An unauthorized session must still be rejected before any provider call.
	if _, err := svc.ChatCompletions(t.Context(), "unauthorized", "session-dialog", "sync-session", imageHistory, "", nil, "", streamConfig, true, true, false, func(string) error { t.Fatal("unauthorized stream emitted data"); return nil }); !errors.Is(err, ErrChatSessionAccessDenied) || readStored("sync-session") != before || imageCalls.Load() != 1 {
		t.Fatal("unauthorized stream changed state or contacted provider", err)
	}
	// The shared model driver now streams multimodal history. A non-SSE
	// response to a streaming request must not overwrite a committed answer.
	if _, err := svc.ChatCompletions(t.Context(), "session-user", "session-dialog", "sync-session", imageHistory, "", nil, "", streamConfig, true, true, false, func(string) error { t.Fatal("invalid stream emitted data"); return nil }); err == nil || readStored("sync-session") != before || imageCalls.Load() != 2 {
		t.Fatal("invalid provider stream changed state or was accepted", err)
	}
	frames = nil
	if _, err := svc.ChatCompletions(t.Context(), "session-user", "session-dialog", "sync-session", imageHistory, "", nil, "", streamConfig, true, true, false, func(data string) error { frames = append(frames, data); return nil }); err != nil || len(frames) < 2 || !strings.Contains(frames[len(frames)-2], `"final":true`) || !strings.Contains(frames[len(frames)-1], `"data":true`) || imageCalls.Load() != 3 {
		t.Fatal("multimodal stream failed", frames, err)
	}
	if err := json.Unmarshal([]byte(readStored("sync-session")), &stored); err != nil || len(stored) != 4 || !reflect.DeepEqual(stored[2]["content"], imageParts) || stored[3]["content"] != "vision stream" {
		t.Fatal("stream SQL mismatch", stored, err)
	}
	if _, err := models.NewDummyModel(nil, models.URLSuffix{}).ChatWithMessages(t.Context(), "m", nil, nil, nil, nil); err == nil {
		t.Fatal("unsupported model succeeded")
	}
}
