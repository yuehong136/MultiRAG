package component

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"

	"multirag/internal/tokenizer"
)

type windowedChat struct{ *capturingChatModel }

func (*windowedChat) ContextWindow() int { return 100 }

func TestLLMContextWindowAfterHistoryAndAttachments(t *testing.T) {
	image := "data:image/png;base64,YWJj"
	original := strings.Repeat(" abc", 200)
	msgs := buildMessagesWithImages("rules", original, []string{image})
	msgs = append(msgs[:1:1], schema.Message{Role: schema.Assistant, Content: "old answer"}, msgs[1])
	calls := 0
	ctx := WithModelResolver(t.Context(), func(_ context.Context, _ *gorm.DB, id string) (model.ToolCallingChatModel, error) {
		if id != "budget-model" {
			t.Fatalf("unexpected resolved model %q", id)
		}
		return &windowedChat{&capturingChatModel{generate: func(in []*schema.Message, opts ...model.Option) (*schema.Message, error) {
			calls++
			if len(in) != 2 || in[0].Role != schema.System || in[1].Role != schema.User {
				t.Fatal(in)
			}
			parts := in[1].UserInputMultiContent
			if len(parts) != 2 || parts[0].Text == "" || tokenizer.NumTokensFromString(parts[0].Text) > 96 || *parts[1].Image.URL != image {
				t.Fatal(parts)
			}
			if maxTokens := model.GetCommonOptions(nil, opts...).MaxTokens; maxTokens == nil || *maxTokens != 2 {
				t.Fatal(maxTokens)
			}
			return schema.AssistantMessage("ok", nil), nil
		}}}, nil
	})
	limit := 2
	if _, err := (&einoChatInvoker{}).Invoke(ctx, nil, ChatInvokeRequest{ModelName: "budget-model", Messages: msgs, MaxTokens: &limit}); err != nil || calls != 1 || msgs[2].UserInputMultiContent[0].Text != original {
		t.Fatal(err, calls)
	}
	if _, err := fitLLMMessages([]schema.Message{{Role: schema.User}}, 0); err == nil {
		t.Fatal("empty user turn accepted")
	}
}

func TestLLMRejectsBlankModelBeforeResolution(t *testing.T) {
	ctx := WithModelResolver(t.Context(), func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error) {
		t.Fatal("a blank model must never reach the tenant resolver")
		return nil, nil
	})
	for _, id := range []string{"", "  \t"} {
		_, err := (&einoChatInvoker{}).Invoke(ctx, nil, ChatInvokeRequest{
			ModelName: id,
			Messages:  []schema.Message{{Role: schema.User, Content: "hello"}},
		})
		var invalid *ParamError
		if !errors.As(err, &invalid) || invalid.Field != "model_id" {
			t.Fatalf("model %q: expected a model_id parameter error, got %v", id, err)
		}
	}
}
