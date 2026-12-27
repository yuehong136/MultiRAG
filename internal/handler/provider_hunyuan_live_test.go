package handler_test

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/entity"
	"multirag/internal/testsupport"
)

// Exercise the authenticated application with a provider that exposes inference
// but denies inventory. Explicit verification must never depend on /models.
func exerciseHunyuanProvider(t *testing.T, j *testsupport.CaseJournal, api string, tokens map[string]string, db *gorm.DB, reader *sql.DB, snapshot func() string) {
	t.Helper()
	j.Event("reserve-hunyuan-provider", map[string]any{"tenant": "owner-tenant", "id": "hunyuan", "instance": "edge"})
	if err := db.Create(&entity.TenantModelProvider{ID: "hunyuan", ProviderName: "Tencent Hunyuan", TenantID: "owner-tenant"}).Error; err != nil {
		t.Fatal(err)
	}
	var inventory, chats, embeddings atomic.Int32
	provider := discoveryMetadataServer(t, j, "hunyuan-local", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer fixture-hunyuan" {
			t.Error("wrong credentials")
			w.WriteHeader(400)
			return
		}
		if r.URL.Path == "/edge/v1/models" {
			inventory.Add(1)
			http.Error(w, "prohibited", 403)
			return
		}
		var body struct {
			Model    string
			Messages []any
			Input    []map[string]string
		}
		if r.Method != "POST" || json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("request body")
			w.WriteHeader(400)
			return
		}
		switch r.URL.Path {
		case "/edge/v1/chat/completions":
			if body.Model != "hy3" || len(body.Messages) != 1 {
				t.Error("probe changed model")
			}
			chats.Add(1)
			fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
		case "/edge/v1/embeddings/multimodal":
			if body.Model != "kinfra-vl-embedding-2b" || len(body.Input) != 1 || body.Input[0]["type"] != "text" {
				t.Error("probe omitted embedding input")
			}
			embeddings.Add(1)
			data := make([]float64, 2048)
			data[0] = 1
			_ = json.NewEncoder(w).Encode(map[string]any{"data": []any{map[string]any{"index": 0, "embedding": data}}})
		default:
			t.Error("wrong provider route", r.URL.Path)
			w.WriteHeader(400)
		}
	}))
	request := func(method, path, actor string, body any, ok bool) {
		t.Helper()
		var reader io.Reader
		if body != nil {
			payload, err := json.Marshal(body)
			if err != nil {
				t.Fatal(err)
			}
			reader = bytes.NewReader(payload)
		}
		req, err := http.NewRequestWithContext(t.Context(), method, api+"/api/v1/providers/Tencent%20Hunyuan"+path, reader)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+tokens[actor])
		response, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer response.Body.Close()
		payload, err := io.ReadAll(response.Body)
		var reply struct {
			Code    int
			Message string
		}
		if err != nil || json.Unmarshal(payload, &reply) != nil || (reply.Code == 0) != ok || bytes.Contains(payload, []byte("fixture-hunyuan")) {
			t.Fatalf("unexpected Hunyuan result %s %d: %s", path, reply.Code, reply.Message)
		}
	}
	draft := map[string]any{"instance_name": "edge", "region": "intl", "api_key": "fixture-hunyuan", "base_url": provider.URL + "/edge/v1", "model_ids": []string{"hy3", "kinfra-vl-embedding-2b"}}
	before := snapshot()
	for _, path := range []string{"/connection", "/instances"} {
		request("POST", path, "owner", map[string]any{"instance_name": "wrong", "region": "unknown", "api_key": "fixture-hunyuan", "base_url": provider.URL + "/edge/v1"}, false)
	}
	request("POST", "/connection", "member", draft, false)
	if snapshot() != before || inventory.Load()+chats.Load()+embeddings.Load() != 0 {
		t.Fatal("rejected endpoint had side effects")
	}
	delete(draft, "instance_name")
	request("POST", "/connection", "owner", draft, true)
	if snapshot() != before || chats.Load() != 1 || embeddings.Load() != 1 || inventory.Load() != 0 {
		t.Fatal("explicit check queried inventory, skipped a model or wrote SQL")
	}
	draft["instance_name"] = "edge"
	request("POST", "/instances", "owner", draft, true)
	var id, modelID, endpoint, region string
	var verified int
	if err := reader.QueryRow(`SELECT i.id,m.id,i.extra::jsonb->>'base_url',i.extra::jsonb->>'region' FROM tenant_model_instance i JOIN tenant_model m ON i.id=m.instance_id WHERE i.provider_id='hunyuan' AND m.model_name='hy3'`).Scan(&id, &modelID, &endpoint, &region); err != nil || region != "intl" || endpoint != provider.URL+"/edge/v1" {
		t.Fatal("connection readback", err)
	}
	if err := reader.QueryRow(`SELECT count(*) FROM tenant_model WHERE instance_id=$1 AND extra::jsonb->>'verify'='success'`, id).Scan(&verified); err != nil || verified != 2 {
		t.Fatal("verification receipts", err, verified)
	}
	path := "/instances/" + id + "/connection?model_id=" + modelID
	before = snapshot()
	request("GET", path, "foreign", nil, false)
	if snapshot() != before {
		t.Fatal("foreign verification changed instance")
	}
	request("GET", path, "owner", nil, true)
	if inventory.Load() != 0 || chats.Load() != 3 || embeddings.Load() != 2 || strings.Contains(endpoint, "fixture-hunyuan") {
		t.Fatal("stored verification selected wrong endpoint or model", chats.Load(), embeddings.Load(), inventory.Load())
	}
	j.Event("hunyuan-declarations", map[string]any{"instance": id, "region": region, "verified": verified, "inventory": inventory.Load(), "chats": chats.Load(), "embeddings": embeddings.Load()})
}
