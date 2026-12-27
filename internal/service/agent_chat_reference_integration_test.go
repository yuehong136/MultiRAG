//go:build integration

package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"
	"multirag/internal/agent/component"
	"multirag/internal/agent/runtime"
	"multirag/internal/entity"
)

func TestAgentExecutionIntegrationChatInstanceReference(t *testing.T) {
	f := newAgentExecutionFixture(t)
	provider, instance, primary, other := agentTestID(), agentTestID(), agentTestID(), agentTestID()
	f.journal.Event("reserve-agent-chat-models", map[string]any{"owner": f.owner, "provider": provider, "instance": instance, "models": []string{primary, other}})
	if err := f.db.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	for _, row := range []any{
		&entity.TenantModelProvider{ID: provider, TenantID: f.owner, ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: instance, InstanceName: "fixture", ProviderID: provider, APIKey: "fixture-key"},
		&entity.TenantModel{ID: primary, ProviderID: provider, InstanceID: instance, ModelName: "chat fixture", ModelType: int(entity.ModelTypeChat)},
		&entity.TenantModel{ID: other, ProviderID: provider, InstanceID: instance, ModelName: "other", ModelType: int(entity.ModelTypeEmbedding)},
	} {
		if err := f.db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	s := f.service()
	calls := 0
	s.modelResolver = func(ctx context.Context, _ *gorm.DB, owner, ref string) (model.ToolCallingChatModel, error) {
		calls++
		if owner != f.owner || ref != primary {
			t.Errorf("invalid resolved model identity")
		}
		return &agentIntegrationModel{}, nil
	}
	invoke := func(owner, ref string, allowed bool) {
		t.Helper()
		prior := calls
		node, err := component.New("Agent", map[string]any{"llm_id": ref, "sys_prompt": "sys", "user_prompt": "question", "max_rounds": 2})
		if err != nil {
			t.Fatal(err)
		}
		outputs, err := node.Invoke(s.WithAgentModels(t.Context(), owner), f.db, nil)
		if allowed {
			if err != nil || outputs["content"] != "controlled model output" || calls != prior+1 {
				t.Fatal(outputs, err, calls)
			}
		} else if err == nil || calls != prior || strings.Contains(err.Error(), ref) || strings.Contains(err.Error(), "fixture-key") {
			t.Fatalf("denied reference reached the model or exposed configuration: %v", err)
		}
	}

	t.Run("instance authorization uses caller transaction", func(t *testing.T) {
		tx := f.db.WithContext(t.Context()).Begin()
		if tx.Error != nil {
			t.Fatal(tx.Error)
		}
		defer tx.Rollback()
		if err := tx.Exec("UPDATE tenant_model_instance SET status = ? WHERE id = ?", "inactive", instance).Error; err != nil {
			t.Fatal(err)
		}
		if id, err := agentChatReference(t.Context(), tx, f.owner, instance); err == nil || id != "" {
			t.Fatalf("transaction disabled instance accepted: %q", id)
		}
		if id, err := agentChatReference(t.Context(), f.db, f.owner, instance); err != nil || id != primary {
			t.Fatalf("outside transaction: %q, %v", id, err)
		}
		cancelled, cancel := context.WithCancel(t.Context())
		cancel()
		if id, err := agentChatReference(cancelled, f.db, f.owner, instance); err == nil || id != "" {
			t.Fatalf("cancelled request returned %q", id)
		}
	})
	exerciseAgentDelegation(t, f, primary, instance)
	exerciseAgentException(t, f, primary)
	invoke(f.owner, primary, true)
	invoke(f.owner, instance, true)
	invoke(f.team, instance, false)
	invoke(f.team, primary, false)
	invoke(f.owner, agentTestID(), false)
	f.exec(t, "UPDATE tenant_model SET model_type = ? WHERE id = ?", int(entity.ModelTypeChat), other)
	invoke(f.owner, instance, false)
	invoke(f.owner, primary, true)
	f.exec(t, "UPDATE tenant_model SET status = ? WHERE id = ?", "inactive", other)
	invoke(f.owner, instance, true)
	f.exec(t, "UPDATE tenant_model_instance SET status = ? WHERE id = ?", "inactive", instance)
	invoke(f.owner, instance, false)
	invoke(f.owner, primary, false)
	f.exec(t, "UPDATE tenant_model_instance SET status = ? WHERE id = ?", "active", instance)
	f.exec(t, "UPDATE tenant_model SET status = ? WHERE id = ?", "inactive", primary)
	invoke(f.owner, instance, false)
	invoke(f.owner, primary, false)
	var active int
	if err := f.read.QueryRow("SELECT count(*) FROM tenant_model WHERE instance_id=$1 AND status='active'", instance).Scan(&active); err != nil || active != 0 {
		t.Fatal(active, err)
	}
	f.journal.Event("agent-chat-models-readback", map[string]any{"active": active, "calls": calls})
}

// The parent returns an actual Eino tool call. Only the model transport is
// controlled. The child resolves its saved instance against the caller's SQL tenant.
type agentDelegateModel struct {
	alias string
	args  string
	child bool
}

func (m *agentDelegateModel) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	if m.child || len(tools) != 1 || tools[0].Name != m.alias {
		return nil, errors.New("unexpected inherited tools")
	}
	return m, nil
}

func (m *agentDelegateModel) Generate(_ context.Context, in []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	if m.child {
		last := in[len(in)-1]
		if last.Role != schema.User || !strings.Contains(last.Content, "Order {sys.query}") || !strings.Contains(last.Content, "private context") {
			return nil, errors.New("child order was not delivered verbatim")
		}
		return schema.AssistantMessage("child result", nil), nil
	}
	for _, msg := range in {
		if msg.Role == schema.Tool {
			if !strings.Contains(msg.Content, "child result") {
				return nil, errors.New("missing child result")
			}
			return schema.AssistantMessage("delegated", nil), nil
		}
	}
	return schema.AssistantMessage("", []schema.ToolCall{{ID: "delegate", Type: "function", Function: schema.FunctionCall{Name: m.alias, Arguments: m.args}}}), nil
}

func (m *agentDelegateModel) Stream(ctx context.Context, in []*schema.Message, opts ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	msg, err := m.Generate(ctx, in, opts...)
	if err != nil {
		return nil, err
	}
	return schema.StreamReaderFromArray([]*schema.Message{msg}), nil
}

func exerciseAgentDelegation(t *testing.T, f *agentExecutionFixture, primary, instance string) {
	t.Helper()
	service := f.service()
	// This is the AgentBottom -> AgentTop edge serialized by Web as a child
	// in tools[].params. The parent and child share the one registered model.
	raw, err := os.ReadFile("../../tests/fixtures/agent_nested_tool.json")
	if err != nil {
		t.Fatal(err)
	}
	var saved map[string]any
	if err = json.Unmarshal(raw, &saved); err != nil {
		t.Fatal(err)
	}
	saved["llm_id"] = primary
	spec := saved["tools"].([]any)[0].(map[string]any)
	child := spec["params"].(map[string]any)
	alias := "Agent_0"
	state := runtime.NewCanvasState("test-run", "agent-task")
	state.SetSys("query", "Parent request")
	ctx := runtime.WithState(t.Context(), state)
	invoke := func(ref, args string, want int) {
		t.Helper()
		child["llm_id"] = ref
		count := 0
		service.modelResolver = func(ctx context.Context, _ *gorm.DB, tenant, id string) (model.ToolCallingChatModel, error) {
			count++
			if tenant != f.owner || id != primary {
				return nil, errors.New("wrong tenant or binding")
			}
			return &agentDelegateModel{child: count == 2, args: args, alias: alias}, nil
		}
		node, err := component.New("Agent", saved)
		if err != nil {
			t.Fatal(err)
		}
		result, err := node.Invoke(service.WithAgentModels(ctx, f.owner), f.db, nil)
		if count != want {
			t.Fatalf("resolved %d models, expected %d (%v)", count, want, err)
		}
		if want == 2 {
			if err != nil || result["content"] != "delegated" {
				t.Fatalf("delegation failed: %v, %v", result, err)
			}
		} else if err == nil || strings.Contains(err.Error(), ref) || strings.Contains(err.Error(), "fixture-key") {
			t.Fatalf("unsafe child delegation: %v", err)
		}
	}
	args := `{"user_prompt":"Order {sys.query}","reasoning":"summarize","context":"private context"}`
	invoke(instance, args, 2)
	spec["name"] = "中文"
	spec["component_name"] = " agENT "
	spec["function_name"] = "7th helper"
	alias = "agent_7th_helper"
	invoke(instance, args, 2)
	delete(spec, "function_name")
	spec["name"] = "Agent"
	spec["component_name"] = "Agent"
	alias = "Agent_0"
	invoke(agentTestID(), args, 1)
	invoke(instance, `{"user_prompt":"order","llm_id":"override"}`, 1)
	child["api_key"] = "fixture-key"
	if _, err := component.New("Agent", saved); err == nil || strings.Contains(err.Error(), "fixture-key") {
		t.Fatal("child provider settings accepted or disclosed")
	}
	delete(child, "api_key")
	child["tools"] = saved["tools"]
	if _, err := component.New("Agent", saved); err == nil {
		t.Fatal("recursive child tool accepted")
	}
}

// An editor stores a reference, never the driver, endpoint or key. Exercise both
// the debug component and the compiled graph through the real provider adapter.
func TestAgentExecutionIntegrationRegisteredLLM(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	s.modelResolver = resolveAgentModel
	if err := f.db.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	provider, instance, modelID, alternate, altModel := agentTestID(), agentTestID(), agentTestID(), agentTestID(), agentTestID()
	f.journal.Event("reserve-custom-models", map[string]any{"owner": f.owner, "provider": provider, "instances": []string{instance, alternate}, "models": []string{modelID, altModel}})
	var calls atomic.Int32
	server := registeredModelServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		path, key := "/chosen/v1/chat/completions", "first-fixture"
		if n == 2 {
			path, key = "/other/v1/chat/completions", "other-fixture"
		}
		if n == 3 {
			key = "rotated-fixture"
		}
		var body struct {
			Model    string
			Stream   bool
			Messages []struct{ Content any }
		}
		if r.URL.Path != path || r.Header.Get("Authorization") != "Bearer "+key || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "custom/chat-v1" || len(body.Messages) == 0 {
			t.Error("wrong endpoint, credentials, model name or messages")
			http.Error(w, "rejected", http.StatusBadRequest)
			return
		}
		if body.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"selected\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
		} else {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"selected"},"finish_reason":"stop"}]}`)
		}
	}))
	defer server.Close()
	if err := f.db.Create(&entity.TenantModelProvider{ID: provider, TenantID: f.owner, ProviderName: "OpenAI-API-Compatible"}).Error; err != nil {
		t.Fatal(err)
	}
	for _, v := range []struct{ instance, id, name, key string }{{instance, modelID, "chosen", "first-fixture"}, {alternate, altModel, "other", "other-fixture"}} {
		extra, err := EncodeProviderInstanceExtra("default", server.URL+"/"+v.name)
		if err != nil {
			t.Fatal(err)
		}
		for _, row := range []any{
			&entity.TenantModelInstance{ID: v.instance, ProviderID: provider, InstanceName: v.name, APIKey: v.key, Extra: extra},
			&entity.TenantModel{ID: v.id, InstanceID: v.instance, ProviderID: provider, ModelName: "custom/chat-v1", ModelType: int(entity.ModelTypeChat)},
		} {
			if err := f.db.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
	}
	debug := func(ctx context.Context, owner, id string, inputs map[string]any, ok bool) {
		t.Helper()
		node, err := component.New("LLM", map[string]any{"llm_id": id, "user_prompt": "question", "max_retries": 0})
		if err != nil {
			t.Fatal(err)
		}
		before := calls.Load()
		out, err := node.Invoke(s.WithAgentModels(ctx, owner), f.db, inputs)
		if ok {
			if err != nil || out["content"] != "selected" || calls.Load() != before+1 {
				t.Fatalf("debug failed: %v", err)
			}
		} else if err == nil || calls.Load() != before || strings.Contains(err.Error(), server.URL) || strings.Contains(err.Error(), "-fixture") {
			t.Fatal("denied debug leaked configuration or reached provider")
		}
	}
	debug(t.Context(), f.owner, modelID, nil, true)
	debug(t.Context(), f.owner, "model:"+altModel, nil, true)
	debug(t.Context(), f.team, modelID, nil, false)
	debug(t.Context(), f.owner, "custom/chat-v1", nil, false)
	for _, field := range []string{"api_key", "base_url", "driver"} {
		debug(t.Context(), f.owner, modelID, map[string]any{field: "injected"}, false)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	debug(ctx, f.owner, modelID, nil, false)
	dsl := json.RawMessage(fmt.Sprintf(`{"components":{
 "begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["source"]},
 "source":{"obj":{"component_name":"LLM","params":{"llm_id":%q,"user_prompt":"{{sys.query}}","max_retries":0}},"upstream":["begin"],"downstream":["answer"]},
 "answer":{"obj":{"component_name":"Message","params":{"content":["{{source@content}}"]}},"upstream":["source"],"downstream":[]}
 }}`, modelID))
	row := f.create(t, s, f.owner, dsl, "me")
	f.exec(t, "UPDATE tenant_model_instance SET api_key = ? WHERE id = ?", "rotated-fixture", instance)
	run := f.reserveRun(t, s)
	out := f.run(t, s, f.owner, row.ID, &AgentRunRequest{Query: "question"})
	wire, err := json.Marshal(out)
	if err != nil || !strings.Contains(string(wire), "selected") || strings.Contains(string(wire), "-fixture") || calls.Load() != 3 || f.record(t, run).Status != "succeeded" {
		t.Fatal("compiled LLM did not resolve its saved model")
	}
	f.exec(t, "UPDATE tenant_model SET status = 'inactive' WHERE id = ?", modelID)
	debug(t.Context(), f.owner, modelID, nil, false)
	var active int
	if err := f.read.QueryRow("SELECT count(*) FROM tenant_model WHERE provider_id=$1 AND status='active'", provider).Scan(&active); err != nil || active != 1 {
		t.Fatal(active, err)
	}
	f.journal.Event("registered-llm-readback", map[string]any{"active": active, "calls": calls.Load()})
}

func TestAgentExecutionIntegrationTransactionModels(t *testing.T) {
	f := newAgentExecutionFixture(t)
	service := NewAgentService()
	if err := f.db.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	provider, instance, modelID := agentTestID(), agentTestID(), agentTestID()
	f.journal.Event("reserve-agent-transaction-models", map[string]any{"provider": provider, "instance": instance, "model_id": modelID})
	var calls atomic.Int32
	host := registeredModelServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body struct {
			Model  string
			Stream bool
		}
		if r.Header.Get("Authorization") != "Bearer private-transaction" || r.URL.Path != "/private/v1/chat/completions" || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "custom@chat" {
			t.Error("unexpected transaction binding")
			http.Error(w, "denied", http.StatusForbidden)
			return
		}
		if body.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"role\":\"assistant\",\"content\":\"selected\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"selected"},"finish_reason":"stop"}]}`)
	}))
	defer host.Close()
	extra, err := EncodeProviderInstanceExtra("default", host.URL+"/private")
	if err != nil {
		t.Fatal(err)
	}
	tx := f.db.WithContext(t.Context()).Begin()
	if tx.Error != nil {
		t.Fatal(tx.Error)
	}
	defer tx.Rollback()
	for _, row := range []any{
		&entity.TenantModelProvider{ID: provider, TenantID: f.owner, ProviderName: "OpenAI-API-Compatible"},
		&entity.TenantModelInstance{ID: instance, ProviderID: provider, InstanceName: "chosen", APIKey: "private-transaction", Extra: extra},
		&entity.TenantModel{ID: modelID, InstanceID: instance, ProviderID: provider, ModelName: "custom@chat", ModelType: int(entity.ModelTypeChat)},
	} {
		if err = tx.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"LLM", "Categorize", "Agent"} {
		t.Run(name, func(t *testing.T) {
			params := map[string]any{"llm_id": modelID, "user_prompt": "question", "max_retries": 0}
			if name == "Categorize" {
				params = map[string]any{"model_id": modelID, "query": "question", "categories": []any{"wrong", "selected"}}
			}
			node, err := component.New(name, params)
			if err != nil {
				t.Fatal(err)
			}
			before := calls.Load()
			if _, err = node.Invoke(service.WithAgentModels(t.Context(), f.owner), f.db, nil); err == nil || calls.Load() != before {
				t.Fatal("another connection saw uncommitted credentials")
			}
			if _, err = node.Invoke(service.WithAgentModels(t.Context(), f.team), tx, nil); err == nil || calls.Load() != before {
				t.Fatal("foreign actor resolved model")
			}
			out, err := node.Invoke(service.WithAgentModels(t.Context(), f.owner), tx, map[string]any{"query": "question"})
			if err != nil || calls.Load() != before+1 || out["content"] != "selected" && out["category"] != "selected" {
				t.Fatalf("transaction model invocation failed: %v (%T)", err, out)
			}
		})
	}
	binding, err := resolveAgentBrowserModel(t.Context(), tx, f.owner, "model:"+modelID)
	if err != nil || binding.TenantID != f.owner || binding.APIKey != "private-transaction" || binding.ModelName != "custom@chat" || binding.BaseURL != host.URL+"/private/v1" {
		t.Fatalf("browser transaction lookup failed (%v)", err)
	}
	rejected := func(ctx context.Context, db *gorm.DB, owner, ref string) {
		t.Helper()
		if _, err := resolveAgentBrowserModel(ctx, db, owner, ref); err == nil || strings.Contains(err.Error(), "private-transaction") || strings.Contains(err.Error(), host.URL) {
			t.Fatal("unauthorized browser model or disclosed credentials")
		}
	}
	rejected(t.Context(), f.db, f.owner, modelID)
	rejected(t.Context(), tx, f.team, modelID)
	rejected(t.Context(), tx, f.owner, "custom@chat@OpenAI-API-Compatible")
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	rejected(cancelled, tx, f.owner, modelID)
	if err = tx.Exec("UPDATE t_ai_tenants SET status='0' WHERE id=?", f.owner).Error; err != nil {
		t.Fatal(err)
	}
	rejected(t.Context(), tx, f.owner, modelID)
	if err = tx.Rollback().Error; err != nil {
		t.Fatal(err)
	}
	node, err := component.New("LLM", map[string]any{"llm_id": modelID, "user_prompt": "question", "max_retries": 0})
	if err != nil {
		t.Fatal(err)
	}
	before := calls.Load()
	if _, err = node.Invoke(service.WithAgentModels(t.Context(), f.owner), f.db, nil); err == nil || calls.Load() != before {
		t.Fatal("model survived rollback")
	}
}
