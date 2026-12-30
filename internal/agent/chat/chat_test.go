package chat

import (
	"context"
	"errors"
	"sync"
	"testing"

	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"
)

type modelFunc func(context.Context, *gorm.DB, Request) (*Response, error)

func (f modelFunc) Invoke(ctx context.Context, db *gorm.DB, r Request) (*Response, error) {
	return f(ctx, db, r)
}

func TestPlanningOnlyUsesRequestModel(t *testing.T) {
	original := DefaultInvoker()
	t.Cleanup(func() { SetDefaultInvoker(original) })
	SetDefaultInvoker(nil)
	messages := []schema.Message{{Role: schema.User, Content: "which docs?"}}
	if _, err := Complete(t.Context(), nil, "name", messages, 20); err == nil {
		t.Fatal("missing invoker")
	}
	var wg sync.WaitGroup
	for i := range 64 {
		wg.Go(func() {
			name := []string{"alice", "bob"}[i%2]
			db := &gorm.DB{}
			inv := modelFunc(func(ctx context.Context, handle *gorm.DB, r Request) (*Response, error) {
				if db != handle || r.Emit != nil || r.ModelName != name || r.APIKey != "" || r.BaseURL != "" || *r.MaxTokens != 20 || r.Thinking != "disabled" {
					return nil, errors.New("leaked invocation")
				}
				return &Response{Content: " " + name + " "}, nil
			})
			SetDefaultInvoker(inv)
			ctx := WithInvoker(t.Context(), inv)
			answer, err := Complete(ctx, db, name, messages, 20)
			if err != nil || answer != name {
				t.Error(answer, err)
			}
		})
	}
	wg.Wait()
}

func TestInvalidPlanningOutput(t *testing.T) {
	sentinel := errors.New("model unavailable")
	for _, result := range []struct {
		response *Response
		err      error
	}{{nil, nil}, {&Response{Content: "  "}, nil}, {nil, sentinel}} {
		inv := modelFunc(func(context.Context, *gorm.DB, Request) (*Response, error) { return result.response, result.err })
		ctx := WithInvoker(t.Context(), inv)
		if _, err := Complete(ctx, nil, "name", []schema.Message{{Role: schema.User, Content: "query"}}, 12); err == nil || (result.err != nil && !errors.Is(err, result.err)) {
			t.Fatal(err)
		}
		canceled, cancel := context.WithCancel(ctx)
		cancel()
		if _, err := Complete(canceled, nil, "name", nil, 0); !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
	}
}
