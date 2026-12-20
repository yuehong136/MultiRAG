package router

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"net/http"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestMemoryAppendScratch(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.Memory{}, &entity.Task{}, &entity.TenantLLM{}); err != nil {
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
	engine, err := elasticsearch.NewEngine(&f.Config.Elasticsearch)
	if err != nil {
		t.Fatal("ES engine")
	}
	defer engine.Close()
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
	f.router.memoryHandler = handler.NewMemoryHandler(service.NewMemoryServiceWithQueue(engine, f.Redis, f.Prefix))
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
	entries, err := f.Redis.XRange(t.Context(), stream, "-", "+").Result()
	if err != nil || len(entries) != 2 {
		t.Fatal("queue length", err)
	}
	for i, user := range []string{owner, "external"} {
		number := int64(9007199254740993 + i)
		id := fmt.Sprint(number)
		var task string
		if err := f.Read.QueryRow("SELECT id FROM t_ai_tasks WHERE doc_id=$1 AND task_type='memory' AND digest=$2", mid, id).Scan(&task); err != nil {
			t.Fatal(err)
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
		status, data := es("GET", "/_doc/"+mid+"_"+id)
		var doc struct {
			Source map[string]any `json:"_source"`
		}
		dec := json.NewDecoder(strings.NewReader(string(data)))
		dec.UseNumber()
		if status != 200 || dec.Decode(&doc) != nil || doc.Source["user_id"] != user || doc.Source["memory_id"] != mid || fmt.Sprint(doc.Source["message_id"]) != id || doc.Source["q_4_vec"] == nil || doc.Source["kb_id"] != nil || doc.Source["_memory_embd_id"] != nil {
			t.Fatal("ES source readback", status)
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
	if err = f.Read.QueryRow("SELECT count(*) FROM t_ai_tasks WHERE doc_id=$1", mid).Scan(&count); err != nil || count != 2 || f.Redis.XLen(t.Context(), stream).Val() != 2 {
		t.Fatal("counter replay left an extra task")
	}
	if hit := call("GET", "messages/"+mid+":9007199254740993/content", f.jwt, "", true).(map[string]any); hit["user_id"] != owner {
		t.Fatal("stale counter overwrote history")
	}
}
