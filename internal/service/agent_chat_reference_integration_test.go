//go:build integration

package service

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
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
	s.modelResolver = func(ctx context.Context, owner, ref string) (model.ToolCallingChatModel, error) {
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
		outputs, err := node.Invoke(s.WithAgentModels(t.Context(), owner), nil)
		if allowed {
			if err != nil || outputs["content"] != "controlled model output" || calls != prior+1 {
				t.Fatal(outputs, err, calls)
			}
		} else if err == nil || calls != prior || strings.Contains(err.Error(), ref) || strings.Contains(err.Error(), "fixture-key") {
			t.Fatalf("denied reference reached the model or exposed configuration: %v", err)
		}
	}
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
		service.modelResolver = func(ctx context.Context, tenant, id string) (model.ToolCallingChatModel, error) {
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
		result, err := node.Invoke(service.WithAgentModels(ctx, f.owner), nil)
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
