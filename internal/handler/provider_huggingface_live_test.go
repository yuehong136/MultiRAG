package handler_test

import (
	"database/sql"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

func exerciseHuggingFaceProvider(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	t.Run("HuggingFacePrivateInference", func(t *testing.T) {
		const root = "/api/v1/providers/HuggingFace"
		const key = "fixture-hf"
		if code, err := svc.AddModelProvider(t.Context(), "HuggingFace", "owner"); code != common.CodeSuccess || err != nil {
			t.Fatal(code, err)
		}
		defer func() {
			if code, err := svc.DeleteModelProvider(t.Context(), "owner", "HuggingFace"); code != common.CodeSuccess || err != nil {
				t.Error(code, err)
			}
		}()
		var lists, calls atomic.Int32
		server := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			auth := r.Header.Get("Authorization")
			if r.URL.Path == "/public/info" && auth == "" {
				fmt.Fprint(w, `{"model_id":"org/public","model_type":"text-generation"}`)
				return
			}
			if auth != "Bearer "+key {
				t.Error("unexpected auth")
			}
			if r.Method == "GET" && strings.HasSuffix(r.URL.Path, "/info") {
				lists.Add(1)
				kind := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/"), "/info")
				cap := map[string]string{"embedding": `{"embedding":{}}`, "chat": `"text-generation"`, "rerank": `{"reranker":{}}`}[kind]
				if cap == "" {
					t.Error("unknown discovery endpoint")
				}
				fmt.Fprintf(w, `{"model_id":"org/%s","model_type":%s,"max_input_length":64}`, kind, cap)
				return
			}
			calls.Add(1)
			if r.Method != "POST" {
				t.Error("unexpected inference verb")
			}
			switch r.URL.Path {
			case "/embedding/embed":
				fmt.Fprint(w, `[[1,2]]`)
			case "/rerank":
				fmt.Fprint(w, `[{"index":0,"score":1}]`)
			case "/chat/v1/chat/completions":
				fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}]}`)
			default:
				t.Errorf("unexpected target %s", r.URL.Path)
				http.Error(w, "private", 400)
			}
		}))
		check := func(method, path, user string, body map[string]any, ok bool) map[string]any {
			t.Helper()
			_, response := request(method, root+path, user, body)
			if (response["code"] == float64(common.CodeSuccess)) != ok || strings.Contains(fmt.Sprint(response), key) {
				t.Fatalf("unexpected or unsafe reply for %s %s (%s), code %v", method, path, user, response["code"])
			}
			data, _ := response["data"].(map[string]any)
			return data
		}
		const discover = "/models/discovery"
		check("POST", discover, "owner", map[string]any{}, false)
		check("POST", discover, "owner", map[string]any{"base_url": server.URL + "/v1"}, false)
		check("POST", discover, "owner", map[string]any{"base_url": server.URL + "/public"}, true)
		for i, kind := range []string{"embedding", "rerank", "chat"} {
			url := server.URL + "/" + kind + "/"
			draft := map[string]any{"base_url": url, "api_key": key}
			check("POST", discover, "", draft, false)
			data := check("POST", discover, "owner", draft, true)
			if data["total"] != float64(1) || calls.Load() != int32(2*i) || lists.Load() != int32(i+1) {
				t.Fatal("discovery invoked a model or returned extra presets", data, calls.Load(), lists.Load())
			}
			row := data["items"].([]any)[0].(map[string]any)
			if row["model_name"] != "org/"+kind || row["model_types"].([]any)[0] != kind || row["max_tokens"] != float64(64) {
				t.Fatal(row)
			}
			draft["model_ids"] = []string{}
			draft["custom_models"] = []any{map[string]any{"model_name": row["model_name"], "model_types": row["model_types"], "max_tokens": row["max_tokens"]}}
			draft["instance_name"] = "hf-" + kind
			check("POST", "/instances", "other", draft, false)
			check("POST", "/instances", "owner", draft, true)
			var id, ref, saved string
			err := db.QueryRow(`SELECT i.id,m.id,i.extra::jsonb->>'base_url' FROM tenant_model m JOIN tenant_model_instance i ON i.id=m.instance_id JOIN tenant_model_provider p ON p.id=m.provider_id WHERE p.provider_name='HuggingFace' AND p.tenant_id='owner-tenant' AND m.model_name=$1 AND i.instance_name=$2 AND m.extra::jsonb->>'verify'='success'`, row["model_name"], draft["instance_name"]).Scan(&id, &ref, &saved)
			if err != nil || strings.TrimRight(saved, "/") != strings.TrimRight(url, "/") {
				t.Fatal("endpoint or verification receipt mismatch", err)
			}
			check("PUT", "/instances/"+id, "owner", map[string]any{"base_url": server.URL + "/untrusted", "verify": false}, false)
			check("GET", "/instances/"+id+"/connection?model_id="+ref, "other", nil, false)
			check("GET", "/instances/"+id+"/connection?model_id="+ref, "owner", nil, true)
		}
		if calls.Load() != 6 || lists.Load() != 3 {
			t.Fatal("unexpected model probes or disclosure", calls.Load(), lists.Load())
		}
	})
}
