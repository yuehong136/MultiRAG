package router

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"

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
	if err := redisengine.Init(&f.Config.Redis); err != nil {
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
