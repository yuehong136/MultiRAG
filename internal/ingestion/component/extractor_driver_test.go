package component

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"sync/atomic"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/testsupport"
)

func TestExtractorCatalogEndpointAndTaskIsolation(t *testing.T) {
	var calls atomic.Int32
	instance := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var input struct {
			Model    string
			Stream   bool
			Messages []struct{ Role, Content string }
		}
		if r.URL.Path != "/private/api/chat" || r.Method != http.MethodPost || json.NewDecoder(r.Body).Decode(&input) != nil || input.Model != "local-test" || input.Stream || len(input.Messages) == 0 {
			t.Errorf("unexpected provider contract: %s %s", r.Method, r.URL.Path)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"done":true,"message":{"role":"assistant","content":"catalog result"}}`))
	}))
	previous := getExtractorChatTargetResolverOverride()
	SetExtractorChatTargetResolverOverride(func(id string) (string, string, string, string, bool) {
		return "", "local-test@oLLaMa", "", instance.URL + "/private///", true
	})
	t.Cleanup(func() { SetExtractorChatTargetResolverOverride(previous) })
	c, err := NewExtractorComponent(map[string]any{"field_name": "summary", "llm_id": "local-test@west@Ollama", "prompt": "Summarize"})
	if err != nil {
		t.Fatal(err)
	}
	input := map[string]any{"chunks": []map[string]any{{"text": "input"}}}
	out, err := c.Invoke(t.Context(), nil, input)
	if err != nil {
		t.Fatal(err)
	}
	if out["chunks"].([]map[string]any)[0]["summary"] != "catalog result" || calls.Load() != 1 {
		t.Fatalf("standalone: %v", out)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if resp, err := (&einoExtractorChatInvoker{}).Chat(ctx, extractorChatRequest{ModelName: "local-test@Ollama", BaseURL: instance.URL}); resp != nil || !errors.Is(err, context.Canceled) {
		t.Fatal("cancelled call dispatched")
	}

	db := withFileComponentTestDB(t)
	for _, stmt := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text, tenant_id text, permission text, created_by text, status text)",
		"INSERT INTO t_ai_knowledgebases VALUES('kb','tenant','team','owner','1')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,status text,role text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','reader','1','normal')",
	} {
		if err := db.Exec(stmt).Error; err != nil {
			t.Fatal(err)
		}
	}
	status := "1"
	if err := db.Create(&entity.Document{ID: "doc", KbID: "kb", Status: &status, ParserConfig: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	denied := errors.New("model unavailable")
	var resolutions atomic.Int32
	resolver := func(_ context.Context, resolved *gorm.DB, tenant, ref string) (model.ToolCallingChatModel, error) {
		if resolved != db {
			t.Fatal("chat resolver lost the component database")
		}
		resolutions.Add(1)
		if tenant != "tenant" || ref != "local-test@west@Ollama" {
			t.Errorf("wrong binding: %q %q", tenant, ref)
		}
		return nil, denied
	}
	if _, err := c.Invoke(WithTaskDocument(t.Context(), "reader", "kb", "doc", resolver), db, input); !errors.Is(err, denied) {
		t.Fatalf("unauthorized model: %v", err)
	}
	if _, err := c.Invoke(WithTaskDocument(t.Context(), "other", "kb", "doc", resolver), db, input); err == nil {
		t.Fatal("unauthorized document accepted")
	}
	if resolutions.Load() != 1 || calls.Load() != 1 {
		t.Fatal("tenant checks bypassed or standalone credentials reused")
	}
}
