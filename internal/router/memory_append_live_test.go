package router

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"

	"multirag/internal/engine/elasticsearch"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

func memoryHTTPFixture(t *testing.T) (*chatRESTFixture, memoryESStore, func(string, string) (int, []byte)) {
	t.Helper()
	if !tokenizer.IsInitialized() {
		if err := tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 1}); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(tokenizer.Close)
	}
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.Memory{}, &entity.MemoryTask{}, &entity.Task{}, &entity.TenantLLM{}, &entity.UserCanvas{}, &entity.UserCanvasVersion{}); err != nil {
		t.Fatal(err)
	}
	owner := f.owner
	index := "memory_" + owner
	base, err := url.Parse(f.Config.Elasticsearch.Hosts)
	if err != nil || base.Hostname() != "127.0.0.1" || base.Scheme != "http" {
		t.Fatal("requires isolated loopback Elasticsearch")
	}
	client := &http.Client{Transport: &http.Transport{Proxy: nil}, Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	t.Cleanup(client.CloseIdleConnections)
	es := func(method, path string) (int, []byte) {
		t.Helper()
		req, err := http.NewRequestWithContext(context.Background(), method, strings.TrimSuffix(base.String(), "/")+"/"+index+path, nil)
		if err != nil {
			t.Fatal("build ES request")
		}
		if f.Config.Elasticsearch.Username != "" {
			req.SetBasicAuth(f.Config.Elasticsearch.Username, f.Config.Elasticsearch.Password)
		}
		res, err := client.Do(req)
		if err != nil {
			t.Fatal("ES unavailable")
		}
		defer res.Body.Close()
		data, err := io.ReadAll(res.Body)
		if err != nil {
			t.Fatal(err)
		}
		return res.StatusCode, data
	}
	f.Journal.Event("reserve-memory-append", map[string]any{"index": index, "queue": f.Prefix + "te.0.common"})
	if code, _ := es("HEAD", ""); code != 404 {
		t.Fatalf("index precondition %d", code)
	}
	t.Cleanup(func() {
		if code, _ := es("DELETE", ""); code != 200 && code != 404 {
			t.Error("delete index")
		}
		code, _ := es("HEAD", "")
		f.Journal.Event("cleanup-memory-append", map[string]any{"index": index, "absent": code == 404})
		if code != 404 {
			t.Error("index survived")
		}
	})
	engine, err := elasticsearch.NewEngine(f.Config.Elasticsearch)
	if err != nil {
		t.Fatal("ES engine")
	}
	t.Cleanup(func() {
		if err := engine.Close(); err != nil {
			t.Error(err)
		}
	})
	return f, engine, es
}

func TestMemoryAppendScratch(t *testing.T) {
	f, engine, es := memoryHTTPFixture(t)
	owner := f.owner
	index := "memory_" + owner
	var calls atomic.Int64
	tei := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body struct{ Inputs []string }
		if r.URL.Path != "/embed" || json.NewDecoder(r.Body).Decode(&body) != nil || len(body.Inputs) != 1 || body.Inputs[0] != "User Input: fixture\nAgent Response: ok" {
			t.Error("invalid embedding request")
			http.Error(w, "bad request", 400)
			return
		}
		fmt.Fprint(w, "[[1,0,0,0]]")
	}))
	name, kind := "memory-append-tei", "embedding"
	t.Setenv("COMPOSE_PROFILES", "tei-cpu")
	t.Setenv("TEI_MODEL", name)
	t.Setenv("TEI_BASE_URL", tei.URL)
	model := &entity.TenantLLM{TenantID: owner, LLMFactory: "Builtin", LLMName: &name, ModelType: &kind, Status: "1"}
	if err := f.DB.Create(model).Error; err != nil {
		t.Fatal(err)
	}
	mid := f.Prefix + "bank"
	if err := f.DB.Create(&entity.Memory{ID: mid, TenantID: owner, Name: mid, Permissions: "me", TenantEmbdID: new(fmt.Sprint(model.ID))}).Error; err != nil {
		t.Fatal(err)
	}
	memories := service.NewMemoryServiceWithQueue(engine, f.Redis, f.Prefix)
	f.router.memoryHandler = handler.NewMemoryHandler(memories)
	agents := service.NewAgentServiceWithMemory(memories)
	f.router.agentHandler = handler.NewAgentHandler(agents)
	f.router.botHandler = handler.NewBotHandler(service.NewBotService(agents, service.NewChatSessionService()))
	call := f.serve(t)
	body := `{"memory_id":"` + mid + `","agent_id":"agent","session_id":"session","user_id":"external","user_input":"fixture","agent_response":"ok"}`
	stream, counter := f.Prefix+"te.0.common", f.Prefix+"id_generator:memory"
	call("POST", "messages", f.foreign, body, false)
	call("POST", "messages", f.jwt, strings.Replace(body, `"`+mid+`"`, `["`+mid+`","missing"]`, 1), false)
	call("POST", "messages", f.key, strings.Replace(body, `"user_id":"external",`, "", 1), false)
	call("POST", "messages", f.jwt, strings.Replace(body, `"agent_id"`, `"operation_id":"managed","agent_id"`, 1), false)
	if err := f.Redis.Set(t.Context(), stream, "not-stream", 0).Err(); err != nil {
		t.Fatal(err)
	}
	call("POST", "messages", f.jwt, body, false)
	if err := f.Redis.Del(t.Context(), stream).Err(); err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 0 || f.Redis.Exists(t.Context(), counter).Val() != 0 {
		t.Fatal("denied request had side effects")
	}
	if err := f.Redis.Set(t.Context(), counter, "9007199254740992", 0).Err(); err != nil {
		t.Fatal(err)
	}
	call("POST", "messages", f.jwt, strings.Replace(body, `"`+mid+`"`, `["`+mid+`","`+mid+`"]`, 1), true)
	call("POST", "messages", f.key, body, true)
	if calls.Load() != 2 {
		t.Fatal("duplicate or missing embeddings")
	}
	// A run must save its rendered response exactly once under the caller, even
	// when the canvas has a user_id override and no explicit memory_save flag.
	if redisengine.Get() != nil {
		t.Fatal("expected private Redis client")
	}
	if err := redisengine.InitWithConfig(t.Context(), f.Config.Redis); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := redisengine.Close(); err != nil {
			t.Error(err)
		}
	})
	canvasID := utility.GenerateUUID()
	title := "memory agent"
	var dsl entity.JSONMap
	if err := json.Unmarshal([]byte(fmt.Sprintf(`{"components":{"begin":{"obj":{"component_name":"Begin","params":{}},"downstream":["message"],"upstream":[]},"message":{"obj":{"component_name":"Message","params":{"text":"ok","memory_ids":[%q],"user_id":"spoof"}},"downstream":[],"upstream":["begin"]}}}`, mid)), &dsl); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Create(&entity.UserCanvas{ID: canvasID, UserID: owner, Permission: "me", Title: &title, DSL: dsl}).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Create(&entity.UserCanvasVersion{ID: utility.GenerateUUID(), UserCanvasID: canvasID, Release: true, DSL: dsl}).Error; err != nil {
		t.Fatal(err)
	}
	path := "agents/" + canvasID + "/run"
	const query = `{"query":"fixture"}`
	call("POST", path, f.foreign, query, false)
	if calls.Load() != 2 || f.Redis.XLen(t.Context(), stream).Val() != 2 {
		t.Fatal("unauthorized run saved memory")
	}
	app := gin.New()
	f.router.Setup(app)
	server := testsupport.NewHTTP(t, app)
	run := func(path, query, auth string, chat bool) string {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPost, server.URL+"/api/v1/"+path, strings.NewReader(query))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Authorization", "Bearer "+auth)
		req.Header.Set("Content-Type", "application/json")
		res, err := server.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		raw, err := io.ReadAll(res.Body)
		res.Body.Close()
		if err != nil || res.StatusCode != 200 || !strings.HasSuffix(string(raw), "data:[DONE]\n\n") || strings.Count(string(raw), "[DONE]") != 1 {
			t.Fatalf("invalid memory run stream for %s: %d", path, res.StatusCode)
		}
		if auth == f.beta && (strings.Contains(string(raw), "memory_error") || strings.Contains(string(raw), mid)) {
			t.Fatal("private memory state leaked to a visitor")
		}
		var runID, sessionID, activeKey string
		messages, finished := 0, false
		for _, line := range strings.Split(string(raw), "\n") {
			if !strings.HasPrefix(line, "data: ") {
				continue
			}
			var event service.AgentRunEvent
			if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &event); err != nil || len(event.RunID) != 32 {
				t.Fatal("invalid agent stream identity", err)
			}
			if runID == "" {
				runID = event.RunID
				sessionID = event.SessionID
				activeKey = fmt.Sprintf("agent-runtime-session:v1:%x", sha256.Sum256([]byte(sessionID)))
				base := "agent:execution:" + runID
				keys := []string{base, base + ":cancel", base + ":lock", "agent:cp:" + runID, activeKey}
				if chat {
					scope, err := json.Marshal([]string{owner, canvasID, sessionID})
					if err != nil {
						t.Fatal(err)
					}
					keys = append(keys, fmt.Sprintf("agent:chat:%x", sha256.Sum256(scope)))
				}
				f.Journal.Event("agent-memory-run", map[string]any{"keys": keys})
				t.Cleanup(func() {
					ctx := context.Background()
					if err := f.Redis.Del(ctx, keys...).Err(); err != nil {
						t.Error(err)
					}
					n, err := f.Redis.Exists(ctx, keys...).Result()
					f.Journal.Event("agent-memory-cleanup", map[string]any{"absent": err == nil && n == 0})
					if err != nil || n != 0 {
						t.Error("agent run records survived cleanup")
					}
				})
			}
			if event.RunID != runID || event.SessionID != sessionID || event.TaskID != sessionID || event.Event == "error" {
				t.Fatal("agent run failed")
			}
			if event.Event == "message" {
				messages++
				if event.Data["content"] != "ok" {
					t.Fatal("message changed")
				}
			}
			if event.Event == "workflow_finished" {
				finished = true
			}
		}
		if !finished || messages != 1 {
			t.Fatal("missing or repeated agent message", calls.Load(), messages, finished)
		}
		if len(sessionID) != 32 || sessionID == runID {
			t.Fatal("agent memory must use a session ID distinct from the execution ID")
		}
		if n, err := f.Redis.Exists(t.Context(), activeKey).Result(); err != nil || n != 0 {
			t.Fatal("finished run retained its active session binding", err)
		}
		return sessionID
	}
	single := run(path, query, f.jwt, false)
	apiSession := run(path, query, f.key, false)
	chat := run("agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"query":"fixture","stream":true,"release":false}`, canvasID), f.jwt, true)
	if calls.Load() != 5 || single == chat || apiSession == single || apiSession == chat {
		t.Fatal("missing or repeated embedding")
	}
	// Beta requests resolve to the publisher for canvas access only. A
	// returning visitor must not gain write access via the pinned session.
	public := "agentbots/" + canvasID + "/completions"
	shared := run(public, `{"question":"fixture","user_id":"spoof","stream":true,"release":true}`, f.beta, true)
	continued := run(public, fmt.Sprintf(`{"session_id":%q,"question":"fixture","stream":true,"release":true}`, shared), f.beta, true)
	if continued != shared {
		t.Fatal("shared chat did not resume its own session")
	}
	if calls.Load() != 5 || f.Redis.XLen(t.Context(), stream).Val() != 5 || f.Redis.Get(t.Context(), counter).Val() != "9007199254740997" {
		t.Fatal("shared chat persisted as publisher", calls.Load(), f.Redis.XLen(t.Context(), stream).Val())
	}
	if status, _ := es("GET", "/_doc/"+mid+"_9007199254740998"); status != http.StatusNotFound {
		t.Fatal("unexpected shared memory source", status)
	}
	expectedSessions := []string{"session", "session", single, apiSession, chat}
	entries, err := f.Redis.XRange(t.Context(), stream, "-", "+").Result()
	if err != nil || len(entries) != len(expectedSessions) {
		t.Fatal("queue length", err)
	}
	for i, user := range []string{owner, "external", owner, owner, owner} {
		number := int64(9007199254740993 + i)
		id := fmt.Sprint(number)
		var task, progressMessage string
		var progress float64
		if err := f.Read.QueryRow("SELECT id, progress, progress_msg FROM t_ai_tasks WHERE doc_id=$1 AND task_type='memory' AND digest=$2", mid, id).Scan(&task, &progress, &progressMessage); err != nil {
			t.Fatal(err)
		}
		if progress != 0 || progressMessage != "" {
			t.Fatal("a new memory task must start with zero progress and a non-null empty message")
		}
		var payload struct {
			ID     string
			TaskID string         `json:"task_id"`
			Memory string         `json:"memory_id"`
			Source int64          `json:"source_id"`
			Tenant string         `json:"tenant_id"`
			Msg    map[string]any `json:"message_dict"`
		}
		if json.Unmarshal([]byte(entries[i].Values["message"].(string)), &payload) != nil || payload.ID != task || payload.TaskID != task || payload.Source != number || payload.Memory != mid || payload.Tenant != owner || payload.Msg["user_id"] != user {
			t.Fatal("queue binding")
		}
		if i >= 2 && (payload.Msg["agent_id"] != canvasID || payload.Msg["session_id"] != expectedSessions[i]) {
			t.Fatal("queue agent identity")
		}
		status, data := es("GET", "/_doc/"+mid+"_"+id)
		var doc struct {
			Source map[string]any `json:"_source"`
		}
		dec := json.NewDecoder(strings.NewReader(string(data)))
		dec.UseNumber()
		if status != 200 || dec.Decode(&doc) != nil || doc.Source["user_id"] != user || doc.Source["memory_id"] != mid || fmt.Sprint(doc.Source["message_id"]) != id || doc.Source["q_4_vec"] == nil || doc.Source["kb_id"] != nil || doc.Source["_memory_embd_id"] != nil || doc.Source["message_type_kwd"] != "raw" || doc.Source["content_ltks"] == nil || doc.Source["tokenized_content_ltks"] == nil || fmt.Sprint(doc.Source["status_int"]) != "1" || doc.Source["content"] != nil {
			t.Fatal("ES source readback", status)
		}
		if i >= 2 && (doc.Source["agent_id"] != canvasID || doc.Source["session_id"] != expectedSessions[i]) {
			t.Fatal("ES agent identity")
		}
		hit := call("GET", "messages/"+mid+":"+id+"/content", f.jwt, "", true).(map[string]any)
		if hit["content"] != "User Input: fixture\nAgent Response: ok" || hit["user_id"] != user || hit["message_type"] != "raw" {
			t.Fatal("HTTP readback mismatch")
		}
	}
	if err := engine.CreateChunkStore(t.Context(), index, mid, 8, ""); err != nil {
		t.Fatal(err)
	}
	if status, data := es("GET", "/_mapping"); status != 200 || !strings.Contains(string(data), "q_8_vec") || !strings.Contains(string(data), "q_4_vec") {
		t.Fatal("multi-dimension mapping missing")
	}
	// A stale counter must not overwrite the source or leave another task.
	if err := f.Redis.Set(t.Context(), counter, "9007199254740992", 0).Err(); err != nil {
		t.Fatal(err)
	}
	call("POST", "messages", f.key, body, false)
	var count int
	if err = f.Read.QueryRow("SELECT count(*) FROM t_ai_tasks WHERE doc_id=$1", mid).Scan(&count); err != nil || count != 5 || f.Redis.XLen(t.Context(), stream).Val() != 5 {
		t.Fatal("counter replay left an extra task")
	}
	if hit := call("GET", "messages/"+mid+":9007199254740993/content", f.jwt, "", true).(map[string]any); hit["user_id"] != owner {
		t.Fatal("stale counter overwrote history")
	}
}
