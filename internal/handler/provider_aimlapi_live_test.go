package handler_test

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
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

func exerciseAIMLAPIProvider(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	t.Run("AIMLAPIInventoryAndSelection", func(t *testing.T) {
		const path = "/api/v1/providers/aimlapi.com"
		const secret = "fixture-aiml-credential"
		var discovery, probes, firstPageProbes atomic.Int32
		vendor := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if strings.HasPrefix(r.URL.Path, "/empty/") {
				if r.Header.Get("X-AIMLAPI-Source") != "agent/deployment" || r.Header.Get("X-AIMLAPI-Partner-ID") != "fixture-id" {
					t.Error("missing administrator identity")
				}
			} else if r.Header.Get("X-AIMLAPI-Source") != "agent/multirag" || r.Header.Get("X-AIMLAPI-Partner-ID") != "" {
				t.Error("incorrect private endpoint attribution")
			}
			if r.Header.Get("Authorization") != "Bearer "+secret || r.URL.RawQuery != "" {
				t.Error("AIMLAPI credential or query mismatch")
				w.WriteHeader(401)
				return
			}
			switch r.URL.Path {
			case "/inventory/v1/models":
				discovery.Add(1)
				if r.Method != "GET" {
					t.Error("wrong inventory method")
				}
				rows := []map[string]any{{"id": "openai/gpt-4o", "type": "openai/chat-completions", "info": map[string]int{"contextLength": 32000}}, {"id": "openai/gpt-4o", "type": "openai/embeddings"}, {"id": "voice-only", "type": "internal/text-to-speech"}}
				for i := 0; i < 102; i++ {
					rows = append(rows, map[string]any{"id": fmt.Sprintf("z-model-%03d", i), "type": "anthropic/messages"})
				}
				if err := json.NewEncoder(w).Encode(map[string]any{"data": rows, "total": len(rows)}); err != nil {
					t.Error(err)
				}
			case "/inventory/v1/chat/completions":
				probes.Add(1)
				var body struct{ Model string }
				if r.Method != "POST" || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "z-model-101" && body.Model != "z-model-000" {
					t.Error("probed a model outside the selected set")
					w.WriteHeader(400)
					return
				}
				if body.Model == "z-model-000" {
					firstPageProbes.Add(1)
				}
				fmt.Fprint(w, `{"choices":[{"finish_reason":"stop","message":{"content":"yes"}}]}`)
			case "/empty/v1/models":
				fmt.Fprint(w, `[]`)
			case "/partial/v1/models":
				fmt.Fprint(w, `{"data":[],"has_more":true}`)
			case "/broken/v1/models", "/broken/v1/chat/completions":
				http.Error(w, "vendor-private "+secret, 401)
			default:
				t.Errorf("unexpected AIMLAPI path %s", r.URL.Path)
				w.WriteHeader(404)
			}
		}))
		check := func(user, route string, body map[string]any, pass bool) map[string]any {
			t.Helper()
			_, response := request("POST", path+route, user, body)
			if (response["code"] == float64(common.CodeSuccess)) != pass || strings.Contains(fmt.Sprint(response), secret) || strings.Contains(fmt.Sprint(response), "vendor-private") {
				t.Fatalf("unsafe response or wrong result on %s (code %v)", route, response["code"])
			}
			data, _ := response["data"].(map[string]any)
			return data
		}
		count := func(want int) {
			t.Helper()
			var found int
			if err := db.QueryRow(`SELECT count(*) FROM tenant_model m JOIN tenant_model_provider p ON p.id=m.provider_id WHERE p.provider_name=$1`, models.AIMLAPIProvider).Scan(&found); err != nil || found != want {
				t.Fatalf("AIMLAPI registered %d models, want %d: %v", found, want, err)
			}
		}
		draft := map[string]any{"api_key": secret, "base_url": vendor.URL + "/inventory"}
		t.Setenv("AIMLAPI_API_URL", vendor.URL+"/empty/v1/")
		t.Setenv("AIMLAPI_SOURCE", "agent/deployment")
		t.Setenv("AIMLAPI_PARTNER_ID", "fixture-id")
		const discover = "/models/discovery"
		check("", discover, draft, false)
		check("owner", discover+"?page_size=101", draft, false)
		check("owner", discover, map[string]any{"base_url": vendor.URL + "/inventory"}, false)
		check("owner", discover, map[string]any{"api_key": secret, "base_url": vendor.URL + "/../inventory"}, false)
		check("owner", discover, map[string]any{"api_key": secret, "base_url": vendor.URL + "/partial"}, false)
		check("owner", discover, map[string]any{"api_key": secret, "base_url": vendor.URL + "/broken"}, false)
		if data := check("owner", discover, map[string]any{"api_key": secret}, true); data["total"] != float64(9) {
			t.Fatal("missing static inventory on empty provider reply")
		}
		first := check("owner", discover+"?page=1&page_size=100", draft, true)
		second := check("owner", discover+"?page=2&page_size=100", draft, true)
		if discovery.Load() != 2 || probes.Load() != 0 || first["total"] != float64(111) || second["total"] != float64(111) || len(first["items"].([]any)) != 100 || len(second["items"].([]any)) != 11 {
			t.Fatalf("incorrect page totals or inference during discovery (requests %d)", discovery.Load())
		}
		var previous string
		var merged, static bool
		for _, page := range []map[string]any{first, second} {
			for _, item := range page["items"].([]any) {
				row := item.(map[string]any)
				name := row["model_name"].(string)
				if name <= previous || row["rank"] != float64(500) {
					t.Error("misordered or duplicate model")
				}
				previous = name
				switch name {
				case "openai/gpt-4o":
					merged = row["max_tokens"] == float64(128000) && row["is_tools"] == true && row["source"] == "remote" && fmt.Sprint(row["model_types"]) == "[chat image2text embedding]" && fmt.Sprint(row["features"]) == "[is_tools]"
				case "openai/gpt-4o-mini":
					static = row["source"] == "static" && row["is_tools"] == true
				}
			}
		}
		if !merged || !static || previous != "z-model-101" {
			t.Fatal("incorrect model union, static metadata, or page boundary")
		}
		count(0)
		if code, err := svc.AddModelProvider(t.Context(), models.AIMLAPIProvider, "owner"); code != common.CodeSuccess || err != nil {
			t.Fatalf("add AIMLAPI provider: %v %v", code, err)
		}
		t.Cleanup(func() {
			ctx, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), 5*time.Second)
			defer cancel()
			if code, err := svc.DeleteModelProvider(ctx, "owner", models.AIMLAPIProvider); err != nil || code != common.CodeSuccess {
				t.Errorf("delete isolated AIMLAPI registration: %v %v", code, err)
			}
			var remaining int
			if err := db.QueryRow("SELECT count(*) FROM tenant_model WHERE model_name IN ('z-model-000','z-model-101')").Scan(&remaining); err != nil || remaining != 0 {
				t.Errorf("AIMLAPI children remained after deletion: %v count=%d", err, remaining)
			}
		})
		other := first["items"].([]any)[9].(map[string]any)["model_name"].(string)
		if other != "z-model-000" {
			t.Fatal("first-page model not found")
		}
		custom := func(name string) map[string]any {
			return map[string]any{"model_name": name, "model_types": []string{"chat"}, "max_tokens": 8192}
		}
		selected := map[string]any{"api_key": secret, "base_url": vendor.URL + "/inventory/v1/", "custom_models": []any{custom(other), custom(previous)}, "model_ids": []string{}}
		check("owner", "/connection", selected, true)
		if probes.Load() != 2 || firstPageProbes.Load() != 1 {
			t.Fatal("draft did not verify each of the two selected models exactly once")
		}
		count(0)
		selected["instance_name"] = "remote"
		check("other", "/instances", selected, false)
		count(0)
		selected["base_url"] = vendor.URL + "/broken"
		check("owner", "/instances", selected, false)
		count(0)
		selected["base_url"] = vendor.URL + "/inventory/v1"
		check("owner", "/instances", selected, true)
		count(2)
		var tenant, name string
		if err := db.QueryRow(`SELECT p.tenant_id,string_agg(m.model_name,',' ORDER BY m.model_name) FROM tenant_model m JOIN tenant_model_provider p ON p.id=m.provider_id WHERE p.provider_name=$1 GROUP BY p.tenant_id`, models.AIMLAPIProvider).Scan(&tenant, &name); err != nil || tenant != "owner-tenant" || name != other+","+previous {
			t.Fatalf("incorrect stored AIMLAPI selection: %v", err)
		}
		// SaveInstance re-verifies the draft under the same selected identities.
		if discovery.Load() != 2 || probes.Load() != 4 || firstPageProbes.Load() != 2 {
			t.Fatalf("unexpected probes after registration: %d inventory, %d selected, %d first page", discovery.Load(), probes.Load(), firstPageProbes.Load())
		}
	})
}
