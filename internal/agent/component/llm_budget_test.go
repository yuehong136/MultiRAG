package component

import (
	"context"
	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"multirag/internal/tokenizer"
	"strings"
	"testing"
)

type windowedChat struct{ *capturingChatModel }

func (*windowedChat) ContextWindow() int { return 100 }

func TestLLMContextWindowAfterHistoryAndAttachments(t *testing.T) {
	image := "data:image/png;base64,YWJj"
	original := strings.Repeat(" abc", 200)
	msgs := buildMessagesWithImages("rules", original, []string{image})
	msgs = append(msgs[:1:1], schema.Message{Role: schema.Assistant, Content: "old answer"}, msgs[1])
	calls := 0
	ctx := WithModelResolver(t.Context(), func(context.Context, string) (model.ToolCallingChatModel, error) {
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
	if _, err := (&einoChatInvoker{}).Invoke(ctx, ChatInvokeRequest{Messages: msgs, MaxTokens: &limit}); err != nil || calls != 1 || msgs[2].UserInputMultiContent[0].Text != original {
		t.Fatal(err, calls)
	}
	if _, err := fitLLMMessages([]schema.Message{{Role: schema.User}}, 0); err == nil {
		t.Fatal("empty user turn accepted")
	}
}
