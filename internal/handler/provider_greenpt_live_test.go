package handler_test

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/entity/models"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

func exerciseGreenPTProvider(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	t.Run("GreenPTInventoryAndSelection", func(t *testing.T) {
		const secret = "fixture-green-token"
		const root = "/api/v1/providers/GreenPT"
		var lists, probes atomic.Int32
		var denied atomic.Bool
		server := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if denied.Load() {
				http.Error(w, "vendor-private "+secret, 401)
				return
			}
			auth := "Bearer "
			if r.URL.Path == "/private/v1/listen" {
				auth = "Token "
			}
			if r.Header.Get("Authorization") != auth+secret {
				t.Error("authorization lost")
				http.Error(w, "unauthorized", 401)
				return
			}
			if r.Method == "GET" && r.URL.Path == "/private/v1/models" {
				lists.Add(1)
				fmt.Fprint(w, `{"data":[{"id":"glm-5.2"},{"id":"green-rerank"},{"id":"qwen3-embedding-8b"},{"id":"green-s"}]}`)
				return
			}
			probes.Add(1)
			var body struct{ Model string }
			if auth == "Bearer " && json.NewDecoder(r.Body).Decode(&body) != nil {
				t.Error("invalid probe")
				return
			}
			switch r.URL.Path {
			case "/private/v1/chat/completions":
				if body.Model != "glm-5.2" {
					t.Error("unexpected chat")
				}
				fmt.Fprint(w, `{"choices":[{"message":{"content":"yes"},"finish_reason":"stop"}]}`)
			case "/private/v1/embeddings":
				if body.Model != "qwen3-embedding-8b" {
					t.Error("unexpected embedding")
				}
				fmt.Fprint(w, `{"data":[{"index":0,"embedding":[1,2]}]}`)
			case "/private/v1/rerank":
				if body.Model != "green-rerank" {
					t.Error("unexpected rerank")
				}
				fmt.Fprint(w, `{"results":[{"index":0,"relevance_score":0.3}]}`)
			case "/private/v1/listen":
				head := make([]byte, 4)
				if _, err := io.ReadFull(r.Body, head); err != nil || string(head) != "RIFF" || r.URL.Query().Get("model") != "green-s" || r.Header.Get("Content-Type") != "audio/wav" {
					t.Error("invalid recording")
				}
				fmt.Fprint(w, `{"results":{"channels":[{"alternatives":[{"transcript":"test"}]}]}}`)
			default:
				t.Errorf("unexpected probe %s", r.URL.Path)
				http.Error(w, "invalid", 400)
			}
		}))
		check := func(user, path string, body map[string]any, success bool) map[string]any {
			t.Helper()
			_, resp := request("POST", root+path, user, body)
			if (resp["code"] == float64(common.CodeSuccess)) != success || strings.Contains(fmt.Sprint(resp), secret) || strings.Contains(fmt.Sprint(resp), "vendor-private") {
				t.Fatalf("invalid or unsafe response at %s, code %v", path, resp["code"])
			}
			data, _ := resp["data"].(map[string]any)
			return data
		}
		draft := map[string]any{"api_key": secret, "base_url": server.URL + "/private/v1"}
		const discover = "/models/discovery"
		check("", discover, draft, false)
		check("owner", discover, map[string]any{"base_url": server.URL + "/private"}, false)
		selected := []map[string]any{}
		for page := 1; page <= 2; page++ {
			data := check("owner", fmt.Sprintf("%s?page=%d&page_size=4", discover, page), draft, true)
			if data["total"] != float64(7) {
				t.Fatal("inventory count", data)
			}
			for _, raw := range data["items"].([]any) {
				row := raw.(map[string]any)
				if row["source"] != "remote" {
					continue
				}
				if (row["is_tools"] == true) != (row["model_name"] == "glm-5.2") {
					t.Fatal("incorrect tool declaration")
				}
				selected = append(selected, map[string]any{"model_name": row["model_name"], "model_types": row["model_types"], "is_tools": row["is_tools"], "max_tokens": row["max_tokens"]})
			}
		}
		if lists.Load() != 2 || probes.Load() != 0 || len(selected) != 4 {
			t.Fatal("unexpected discovery side effects", lists.Load(), probes.Load())
		}
		if code, err := svc.AddModelProvider(t.Context(), models.GreenPTProvider, "owner"); code != common.CodeSuccess || err != nil {
			t.Fatal(code, err)
		}
		t.Cleanup(func() {
			ctx, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), 5*time.Second)
			defer cancel()
			if code, err := svc.DeleteModelProvider(ctx, "owner", models.GreenPTProvider); code != common.CodeSuccess || err != nil {
				t.Errorf("cleanup GreenPT failed %v %v", code, err)
			}
		})
		draft["custom_models"] = selected
		draft["model_ids"] = []string{}
		check("owner", "/connection", draft, true)
		if probes.Load() != 4 {
			t.Fatal("selection not verified exactly once")
		}
		draft["instance_name"] = "office"
		check("other", "/instances", draft, false)
		denied.Store(true)
		check("owner", "/instances", draft, false)
		denied.Store(false)
		var n int
		count := func(want int) {
			if err := db.QueryRow(`SELECT count(*) FROM tenant_model m JOIN tenant_model_provider p ON p.id=m.provider_id WHERE p.provider_name='GreenPT' AND p.tenant_id='owner-tenant'`).Scan(&n); err != nil || n != want {
				t.Fatal("unverified registration", n, err)
			}
		}
		count(0)
		check("owner", "/instances", draft, true)
		count(4)
		if probes.Load() != 8 || lists.Load() != 2 {
			t.Fatal("unexpected model side effects", probes.Load(), lists.Load())
		}
		const chat = "glm-5.2@office@GreenPT"
		if _, err := svc.GetChatModel(t.Context(), "other-tenant", chat); err == nil {
			t.Fatal("cross-tenant model access")
		}
		bound, err := svc.GetChatModel(t.Context(), "owner-tenant", chat)
		if err != nil {
			t.Fatal(err)
		}
		answer, err := bound.ChatWithMessages(t.Context(), []models.Message{{Role: "user", Content: "hi"}}, nil, nil)
		if err != nil || answer == nil || *answer.Answer != "yes" || probes.Load() != 9 {
			t.Fatal("saved binding lost", err)
		}
		_, changed := request("PATCH", root+"/instances/office/models/glm-5.2", "owner", map[string]any{"status": "inactive"})
		if changed["code"] != float64(common.CodeSuccess) {
			t.Fatal("disable failed", changed["code"])
		}
		if _, err := svc.GetChatModel(t.Context(), "owner-tenant", chat); err == nil {
			t.Fatal("disabled model still available")
		}
	})
}
