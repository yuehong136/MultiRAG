package handler_test

import (
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/cloudwego/eino/schema"

	"multirag/internal/common"
	"multirag/internal/entity/models"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

func exerciseProviderToolMatrix(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	for _, tc := range []struct{ provider, model, base string }{
		{"Tencent Hunyuan", "hy3", "/edge/v1"},
		{"TokenHub", "gpt-4o-mini", "/edge/v1"},
		{"OrcaRouter", "orcarouter/auto", "/edge"},
	} {
		t.Run("tool-"+tc.provider, func(t *testing.T) {
			if code, err := svc.AddModelProvider(t.Context(), tc.provider, "owner"); err != nil || code != common.CodeSuccess {
				t.Fatal("add provider", err, code)
			}
			var requests atomic.Int32
			endpoint := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct {
					Model    string
					Tools    []map[string]any
					Messages []models.Message
				}
				if r.Method != http.MethodPost || r.URL.Path != "/edge/v1/chat/completions" || r.Header.Get("Authorization") != "Bearer fixture-first" || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != tc.model || len(body.Tools) != 1 {
					t.Errorf("wrong instance transport, model or tools at %s", r.URL.Path)
					w.WriteHeader(400)
					return
				}
				switch requests.Add(1) {
				case 1:
					fmt.Fprint(w, `{"choices":[{"message":{"tool_calls":[{"type":"function","id":"one","function":{"name":"lookup","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}`)
				case 2:
					if len(body.Messages) != 3 || len(body.Messages[1].ToolCalls) != 1 || body.Messages[2].ToolCallID != "one" {
						t.Error("continuation lost original call")
					}
					fmt.Fprint(w, `{"choices":[{"message":{"content":"done"},"finish_reason":"stop"}]}`)
				default:
					t.Error("out-of-scope or disabled call")
				}
			}))
			defer endpoint.Close()
			prefix := "/api/v1/providers/" + url.PathEscape(tc.provider) + "/instances"
			ids := map[string]string{}
			for _, name := range []string{"first", "second"} {
				base := endpoint.URL + tc.base
				_, created := request("POST", prefix, "owner", map[string]any{"instance_name": name, "base_url": base, "api_key": "fixture-" + name})
				if created["code"] != float64(0) {
					t.Fatal("create instance", created["code"], created["message"])
				}
				path := prefix + "/" + name + "/models"
				_, rows := request("GET", path, "owner", nil)
				for _, entry := range rows["data"].([]any) {
					row := entry.(map[string]any)
					if row["name"] == tc.model {
						if row["is_tools"] != true || row["instance_name"] != name {
							t.Fatal("preset capability or instance lost")
						}
						ids[name] = row["model_id"].(string)
					}
				}
				id := ids[name]
				if id == "" {
					t.Fatal("missing model ID")
				}
				if !strings.Contains(tc.model, "/") && name == "second" {
					_, edit := request("PATCH", path+"/"+tc.model, "owner", map[string]any{"model_id": id, "model_type": []string{"chat"}, "extra": map[string]any{"is_tools": false}})
					if edit["code"] != float64(0) {
						t.Fatal("disable tool", edit["code"])
					}
				}
				var stored, extra string
				if err := db.QueryRow("SELECT i.extra,m.extra FROM tenant_model m JOIN tenant_model_instance i ON i.id=m.instance_id WHERE m.id=$1 AND i.instance_name=$2 AND m.model_name=$3", id, name, tc.model).Scan(&stored, &extra); err != nil || !strings.Contains(stored, base) {
					t.Fatal("incorrect instance readback", err)
				}
				if _, err := svc.GetChatModelByIDWithContext(t.Context(), "other-tenant", id); err == nil {
					t.Fatal("foreign model resolved")
				}
				if name == "second" && !strings.Contains(tc.model, "/") {
					var values map[string]any
					if json.Unmarshal([]byte(extra), &values) != nil || values["is_tools"] != false {
						t.Fatal("explicit false not stored")
					}
					chat, err := svc.GetChatModelByIDWithContext(t.Context(), "owner-tenant", id)
					if err != nil {
						t.Fatal(err)
					}
					if _, err := models.NewEinoChatModel(chat, nil).WithTools([]*schema.ToolInfo{{Name: "lookup"}}); !errors.Is(err, models.ErrUnsupportedCapability) {
						t.Fatal("disabled instance allowed tools", err)
					}
				}
			}
			if ids["first"] == ids["second"] || requests.Load() != 0 {
				t.Fatal("registration unexpectedly called a model or aliased connections")
			}
			chat, err := svc.GetChatModelByIDWithContext(t.Context(), "owner-tenant", ids["first"])
			if err != nil {
				t.Fatal(err)
			}
			model, err := models.NewEinoChatModel(chat, nil).WithTools([]*schema.ToolInfo{{Name: "lookup"}})
			if err != nil {
				t.Fatal(err)
			}
			input := []*schema.Message{schema.UserMessage("go")}
			response, err := model.Generate(t.Context(), input)
			if err != nil || len(response.ToolCalls) != 1 || response.ToolCalls[0].ID != "one" {
				t.Fatal("missing first call", err)
			}
			input = append(input, response, &schema.Message{Role: schema.Tool, Content: "result", ToolCallID: "one"})
			response, err = model.Generate(t.Context(), input)
			if err != nil || response.Content != "done" || requests.Load() != 2 {
				t.Fatal("missing completion", err)
			}
		})
	}
}
