package task

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"

	"github.com/cloudwego/eino/schema"

	"multirag/internal/dao"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

func TestCompilerRegisteredModelOptions(t *testing.T) {
	defer setupPipelineExecutorTestDB(t)()
	db := dao.DB
	if err := db.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	if err := db.Exec("CREATE TABLE t_ai_tenants(id TEXT PRIMARY KEY, status TEXT); INSERT INTO t_ai_tenants VALUES ('tenant','1'),('foreign','1')").Error; err != nil {
		t.Fatal(err)
	}
	requests := make(chan map[string]any, 10)
	srv := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var request map[string]any
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
			t.Error(err)
			w.WriteHeader(400)
			return
		}
		if !strings.HasSuffix(r.URL.Path, "/chat/completions") || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("incorrect registered model endpoint or credential")
		}
		requests <- request
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"compiled"},"finish_reason":"stop"}],"usage":{"total_tokens":3}}`)
	}))
	extra, err := service.EncodeProviderInstanceExtra("default", srv.URL+"/v1")
	if err != nil {
		t.Fatal(err)
	}
	const modelID = "0123456789abcdef0123456789abcdef"
	const otherID = "fedcba9876543210fedcba9876543210"
	for _, row := range []any{
		&entity.TenantModelProvider{ID: "p", TenantID: "tenant", ProviderName: "DeepSeek"},
		&entity.TenantModelInstance{ID: "i", ProviderID: "p", InstanceName: "east", APIKey: "fixture", Extra: extra, Status: "active"},
		&entity.TenantModel{ID: modelID, InstanceID: "i", ProviderID: "p", ModelName: "deepseek-v4-flash", ModelType: int(entity.ModelTypeChat), Status: "active"},
		&entity.TenantModel{ID: otherID, InstanceID: "i", ProviderID: "p", ModelName: "deepseek-chat", ModelType: int(entity.ModelTypeChat), Status: "active"},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	next := func() map[string]any {
		t.Helper()
		select {
		case body := <-requests:
			return body
		default:
			t.Fatal("no outgoing provider request")
			return nil
		}
	}
	ctx := t.Context()
	chat := compilerChat{db: db, tenant: "tenant", llm: modelID}
	temp := 0.25
	for i, selector := range []string{"", "deepseek-v4-flash@east@DeepSeek"} {
		reply, err := chat.Chat(ctx, kc.ChatRequest{LLMID: selector, SystemPrompt: []string{"", "extract"}[i], UserPrompt: "source", Temperature: &temp})
		if err != nil || reply.Content != "compiled" {
			t.Fatalf("registered model %q: %v", selector, err)
		}
		body := next()
		if len(body["messages"].([]any)) != i+1 || body["model"] != "deepseek-v4-flash" || body["max_tokens"] != float64(32768) || body["max_completion_tokens"] != nil || body["temperature"] != temp || body["thinking"].(map[string]any)["type"] != "disabled" {
			t.Fatalf("compiler request: %v", body)
		}
	}
	cap := 420
	if _, err := chat.Chat(ctx, kc.ChatRequest{LLMID: otherID, UserPrompt: "source", MaxTokens: &cap}); err != nil {
		t.Fatal(err)
	}
	if body := next(); body["max_tokens"] != float64(cap) || body["model"] != "deepseek-chat" {
		t.Fatalf("non-V4 compiler request: %v", body)
	}
	ordinary, err := service.ResolveIngestionModel(ctx, db, "tenant", modelID)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := ordinary.Generate(ctx, []*schema.Message{schema.UserMessage("hello")}); err != nil {
		t.Fatal(err)
	}
	if body := next(); body["max_tokens"] != float64(1048576) || body["thinking"].(map[string]any)["type"] != "enabled" {
		t.Fatalf("ordinary defaults changed: %v", body)
	}
	chat.tenant = "foreign"
	for _, selector := range []string{modelID, "deepseek-v4-flash@east@DeepSeek"} {
		if _, err := chat.Chat(ctx, kc.ChatRequest{LLMID: selector, UserPrompt: "source"}); err == nil || len(requests) > 0 {
			t.Fatal("unowned registration reached provider")
		}
	}
}
