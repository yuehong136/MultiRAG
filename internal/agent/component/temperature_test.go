package component

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"
)

func TestAgentAndLLMTemperatureAtModelBoundary(t *testing.T) {
	for _, name := range []string{"LLM", "Agent"} {
		t.Run(name, func(t *testing.T) {
			for _, raw := range []any{0, "0", json.Number("0.0")} {
				params := map[string]any{"llm_id": "model", "user_prompt": "q", "temperature": raw, "temperatureEnabled": true}
				node, err := New(name, params)
				if err != nil {
					t.Fatal(err)
				}
				var seen []*float32
				ctx := WithModelResolver(t.Context(), func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) {
					return &capturingChatModel{generate: func(messages []*schema.Message, opts ...model.Option) (*schema.Message, error) {
						seen = append(seen, model.GetCommonOptions(nil, opts...).Temperature)
						return schema.AssistantMessage("ok", nil), nil
					}}, nil
				})
				for _, input := range []map[string]any{nil, {"temperatureEnabled": false}, nil} {
					if _, err := node.Invoke(ctx, nil, input); err != nil {
						t.Fatal(err)
					}
				}
				params["temperatureEnabled"] = false
				disabled, err := New(name, params)
				if err != nil {
					t.Fatal(err)
				}
				if _, err := disabled.Invoke(ctx, nil, nil); err != nil {
					t.Fatal(err)
				}
				if len(seen) != 4 || seen[0] == nil || *seen[0] != 0 || seen[1] != nil || seen[2] == nil || *seen[2] != 0 || seen[3] != nil {
					t.Fatalf("temperature %T not preserved across enabled/disabled calls: %v", raw, seen)
				}
			}
			for _, invalid := range []any{"NaN", "-1", "2.1", "x", false} {
				if _, err := New(name, map[string]any{"llm_id": "model", "temperature": invalid}); err == nil {
					t.Fatalf("accepted invalid temperature %v", invalid)
				}
			}
		})
	}
}
