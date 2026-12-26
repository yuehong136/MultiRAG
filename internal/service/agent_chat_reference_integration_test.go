//go:build integration

package service

import (
	"context"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"multirag/internal/agent/component"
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
