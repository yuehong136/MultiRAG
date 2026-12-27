package handler_test

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/cli"
	"multirag/internal/common"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

// Exercise supported inventory and ordinary registration through the same
// authenticated fixture. Reads must not auto-register or prune stored IDs.
func exerciseNVIDIAProvider(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	t.Run("NVIDIALiveCatalog", func(t *testing.T) {
		const root = "/api/v1/providers/NVIDIA/instances"
		const secret = "nvidia-test-credential"
		var requests atomic.Int32
		var deny atomic.Bool
		remote := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") != "Bearer "+secret || !strings.HasPrefix(r.URL.Path, "/nim/v1/") {
				t.Error("wrong NVIDIA transport")
			}
			switch r.URL.Path {
			case "/nim/v1/models":
				requests.Add(1)
				if deny.Load() {
					http.Error(w, "vendor-private "+secret, http.StatusForbidden)
					return
				}
				fmt.Fprint(w, `{"data":[{"id":"private/nim-embed"},{"id":"meta/llama-3.1-8b-instruct"},{"id":" private/nim-embed "}]}`)
			case "/nim/v1/chat/completions":
				fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}`)
			default:
				t.Errorf("unexpected provider route %s", r.URL.Path)
				w.WriteHeader(404)
			}
		}))
		if code, err := svc.AddModelProvider(t.Context(), "NVIDIA", "owner"); err != nil || code != common.CodeSuccess {
			t.Fatal("add provider", err)
		}
		t.Cleanup(func() {
			ctx, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), 5*time.Second)
			defer cancel()
			if code, err := svc.DeleteModelProvider(ctx, "owner", "NVIDIA"); err != nil || code != common.CodeSuccess {
				t.Errorf("cleanup NVIDIA: %v", err)
			}
		})
		route := root + "/nim/models"
		call := func(method, path, user string, body map[string]any, success bool) any {
			t.Helper()
			_, reply := request(method, path, user, body)
			if (reply["code"] == float64(common.CodeSuccess)) != success || strings.Contains(fmt.Sprint(reply), secret) || strings.Contains(fmt.Sprint(reply), "vendor-private") {
				t.Fatalf("unsafe NVIDIA response or wrong code on %s: %v", path, reply["code"])
			}
			return reply["data"]
		}
		input := map[string]any{"instance_name": "nim", "api_key": secret, "base_url": remote.URL + "/nim/v1", "model_ids": []string{}, "custom_models": []any{map[string]any{"model_name": "retired/kept", "model_types": []string{"chat"}, "max_tokens": 8192}}}
		call("POST", root, "owner", input, true)
		snapshot := func() string {
			t.Helper()
			var state string
			if err := db.QueryRow(`SELECT jsonb_agg(jsonb_build_array(to_jsonb(m),to_jsonb(i),to_jsonb(p)) ORDER BY m.id)::text FROM tenant_model m JOIN tenant_model_instance i ON i.id=m.instance_id JOIN tenant_model_provider p ON p.id=i.provider_id WHERE p.provider_name='NVIDIA' AND p.tenant_id='owner-tenant'`).Scan(&state); err != nil {
				t.Fatal(err)
			}
			return state
		}
		before := snapshot()
		if !strings.Contains(before, "retired/kept") {
			t.Fatal("registration missing before discovery")
		}
		prior := requests.Load()
		call("GET", route+"?supported=true", "other", nil, false)
		call("GET", route+"?supported=true&page=0", "owner", nil, false)
		inventory := call("GET", route, "owner", nil, true)
		if requests.Load() != prior || !strings.Contains(fmt.Sprint(inventory), "retired/kept") {
			t.Fatal("unauthorized or ordinary read caused discovery")
		}
		page := call("GET", route+"?supported=true&page=2&page_size=1", "owner", nil, true).(map[string]any)
		item := page["items"].([]any)[0].(map[string]any)
		if page["total"] != float64(2) || item["name"] != "private/nim-embed" || item["model_types"].([]any)[0] != "embedding" {
			t.Fatal("live pagination and inferred model type")
		}
		bridge := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != route || r.URL.Query().Get("supported") != "true" || r.Method != "GET" {
				t.Error("CLI lost the inventory selector")
			}
			_, response := request(r.Method, r.URL.RequestURI(), "owner", nil)
			if err := json.NewEncoder(w).Encode(response); err != nil {
				t.Error(err)
			}
		}))
		target, err := url.Parse(bridge.URL)
		if err != nil {
			t.Fatal(err)
		}
		client := cli.NewMultiRAGClient("user")
		client.HTTPClient.Host = target.Hostname()
		client.HTTPClient.Port, _ = strconv.Atoi(target.Port())
		client.HTTPClient.APIKey = "fixture"
		cmd, err := cli.NewParser(`LIST PROVIDER "NVIDIA" INSTANCE "nim" MODELS SYNC;`).Parse(false)
		if err != nil {
			t.Fatal(err)
		}
		response, err := client.ExecuteUserCommand(cmd)
		if err != nil || response == nil {
			t.Fatal("CLI supported models", err)
		}
		rows := response.(*cli.CommonResponse).Data
		if len(rows) != 2 || rows[0]["name"] != "meta/llama-3.1-8b-instruct" || rows[0]["max_tokens"] != float64(131072) {
			t.Fatal("CLI lost curated metadata")
		}
		deny.Store(true)
		call("GET", route+"?supported=true", "owner", nil, false)
		if requests.Load() != prior+3 || snapshot() != before {
			t.Fatal("catalog read mutated storage or retried a failed response")
		}
	})
}
