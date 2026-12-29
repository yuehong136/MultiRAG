package router

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
	"multirag/internal/testsupport"
	"testing"

	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	_ "multirag/internal/ingestion/component"
	"multirag/internal/utility"
)

func newAgentTraceFixture(t *testing.T) *chatRESTFixture {
	t.Helper()
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.UserCanvas{}, &entity.UserCanvasVersion{}, &entity.Task{}); err != nil {
		t.Fatal(err)
	}
	if redisengine.Get() != nil {
		t.Fatal("expected a private Redis client")
	}
	if err := redisengine.InitWithConfig(t.Context(), f.Config.Redis); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := redisengine.Close(); err != nil {
			t.Error(err)
		}
	})
	return f
}

func agentTraceCaller(t *testing.T, f *chatRESTFixture) func(method, path, token, body string, status int) map[string]any {
	t.Helper()
	app := gin.New()
	f.router.Setup(app)
	server := testsupport.NewHTTP(t, app)
	return func(method, path, token, body string, status int) map[string]any {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), method, server.URL+"/api/v1/"+path, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		resp, err := server.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out map[string]any
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil || status != resp.StatusCode {
			t.Fatalf("%s %s HTTP %d want %d: %+v %v", method, path, resp.StatusCode, status, out, err)
		}
		if status == http.StatusOK && strings.Contains(path, "/logs/") && out["code"] == float64(0) && resp.Header.Get("Cache-Control") != "no-store" {
			t.Fatal("cacheable execution trace")
		}
		return out
	}
}

func TestAgentIngestionIsolationScratch(t *testing.T) {
	f := newAgentTraceFixture(t)
	call := agentTraceCaller(t, f)
	for _, category := range []string{"dataflow_canvas", "agent_canvas"} {
		components := map[string]any{"begin": map[string]any{"obj": map[string]any{"component_name": "Begin", "params": map[string]any{}}}}
		if category == "agent_canvas" {
			// An unconnected ingestion node on a relabelled canvas must
			// prevent even a normal Begin node from executing.
			components["parser"] = map[string]any{"obj": map[string]any{"component_name": "Parser", "params": map[string]any{}}}
		}
		id := utility.GenerateUUID()
		title := "Pipeline " + id
		if err := f.DB.Create(&entity.UserCanvas{ID: id, UserID: f.owner, Title: &title, CanvasCategory: category, Permission: "me", DSL: entity.JSONMap{"components": components}}).Error; err != nil {
			t.Fatal(err)
		}
		count, err := f.Redis.DBSize(t.Context()).Result()
		if err != nil {
			t.Fatal(err)
		}
		for _, token := range []string{f.foreign, f.jwt} {
			for path, body := range map[string]string{
				"agents/" + id + "/run":                    "{}",
				"agents/" + id + "/components/begin/debug": `{"params":{}}`,
				"agents/chat/completions":                  fmt.Sprintf(`{"agent_id":%q,"stream":false,"query":"preview"}`, id),
			} {
				result := call("POST", path, token, body, 200)
				if code, ok := result["code"].(float64); !ok || code == 0 || (token == f.jwt && !strings.Contains(strings.ToLower(fmt.Sprint(result["message"])), "pipeline")) {
					t.Fatalf("%s for %s: %v", path, category, result)
				}
			}
			status, reason := 400, "invalid_request_error"
			if token == f.foreign {
				status, reason = 403, "permission_error"
			}
			result := call("POST", "agents/chat/completions", token, fmt.Sprintf(`{"agent_id":%q,"stream":false,"openai-compatible":true,"messages":[{"role":"user","content":"preview"}]}`, id), status)
			if err, ok := result["error"].(map[string]any); !ok || err["type"] != reason {
				t.Fatalf("unexpected OpenAI error: %v", result)
			}
		}
		var sessions int
		if err := f.Read.QueryRowContext(t.Context(), "SELECT count(*) FROM t_ai_api4conversations WHERE dialog_id=$1", id).Scan(&sessions); err != nil || sessions != 0 {
			t.Fatalf("pipeline created an agent session: %d %v", sessions, err)
		}
		if after, err := f.Redis.DBSize(t.Context()).Result(); err != nil || after != count {
			t.Fatalf("pipeline wrote ordinary execution keys: %d -> %d %v", count, after, err)
		}
	}
}

func TestAgentLogsScratch(t *testing.T) {
	f := newAgentTraceFixture(t)
	call := agentTraceCaller(t, f)
	id, message, task := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	title := "Trace " + id
	dsl := entity.JSONMap{"components": map[string]any{"begin": map[string]any{"obj": map[string]any{"component_name": "Begin"}}}}
	if err := f.DB.Create(&entity.UserCanvas{ID: id, UserID: f.owner, Title: &title, CanvasCategory: "agent_canvas", Permission: "me", DSL: dsl}).Error; err != nil {
		t.Fatal(err)
	}
	ctx := t.Context()
	index := "agent-log-task:" + id + ":" + message
	trace := task + "-" + message + "-logs"
	forged := id + "-" + message + "-logs"
	keys := []string{index, trace, forged}
	if n, err := f.Redis.Exists(ctx, keys...).Result(); err != nil || n != 0 {
		t.Fatal("trace keys are not isolated")
	}
	f.Journal.Event("reserve-agent-logs", map[string]any{"keys": keys})
	t.Cleanup(func() {
		ctx := context.Background()
		if err := f.Redis.Del(ctx, keys...).Err(); err != nil {
			t.Error(err)
		}
		n, err := f.Redis.Exists(ctx, keys...).Result()
		f.Journal.Event("agent-logs-cleanup", map[string]any{"absent": err == nil && n == 0, "keys": keys})
		if err != nil || n != 0 {
			t.Error("log cleanup failed")
		}
	})
	put := func(key, value string) {
		t.Helper()
		if err := f.Redis.Set(ctx, key, value, time.Minute).Err(); err != nil {
			t.Fatal(err)
		}
	}
	private, shared := "agents/"+id+"/logs/"+message, "agentbots/"+id+"/logs/"+message
	read := func(path, token string, allowed bool) string {
		t.Helper()
		out := call("GET", path, token, "", 200)
		if code, ok := out["code"].(float64); !ok || (code == 0) != allowed {
			t.Fatalf("access mismatch: %v", out)
		}
		raw, _ := json.Marshal(out["data"])
		return string(raw)
	}
	put(forged, "forged")
	if read(private, f.jwt, true) != "{}" || read(shared, f.beta, true) != "{}" {
		t.Fatal("unsigned canvas key resolved a task")
	}
	put(index, fmt.Sprintf("%q", task))
	if read(private, f.jwt, true) != "{}" {
		t.Fatal("expired log must be empty")
	}
	put(trace, `[{"component_id":"step","trace":[{"path":"Agent","tool_name":"lookup","elapsed_time":0.25,"arguments":{"query":"private"},"result":"private"}]}]`)
	if !strings.Contains(read(private, f.jwt, true), "private") {
		t.Fatal("builder cannot inspect result")
	}
	if raw := read(shared, f.beta, true); raw != `[{"component_id":"step","trace":[{"elapsed_time":0.25,"path":"Agent","tool_name":"lookup"}]}]` {
		t.Fatalf("bad public trace: %s", raw)
	}
	read(private, f.foreign, false)
	if denied := call("GET", private, f.beta, "", http.StatusUnauthorized); denied["code"] != float64(401) || denied["data"] != nil {
		t.Fatal("beta accepted as owner")
	}
	read(shared, f.jwt, false)
	read(shared, f.key, false)
	put(trace, `[{"component_id":"step","trace":[{"tool_name":42}]}]`)
	read(private, f.jwt, false)
	read(shared, f.beta, false)
	put(index, `"foreign-key"`)
	read(private, f.jwt, false)
	read(shared, f.beta, false)
	if err := f.DB.Model(&entity.UserCanvas{}).Where("id=?", id).Update("canvas_category", "dataflow_canvas").Error; err != nil {
		t.Fatal(err)
	}
	put(index, fmt.Sprintf("%q", task))
	put(trace, `[{"component_id":"step","trace":[{"path":"Agent","tool_name":"leaked"}]}]`)
	read(shared, f.beta, false)
	read(private, f.jwt, false)
}
