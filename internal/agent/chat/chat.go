// Package chat is shared by canvas components and retrieval planners.
// Process-wide defaults hold stateless code only. Bind the actor and model on
// the request context, never in this registry.
package chat

import (
	"context"
	"errors"
	"strings"
	"sync"

	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"
)

type Invoker interface {
	Invoke(ctx context.Context, db *gorm.DB, req Request) (*Response, error)
}

type Request struct {
	// Only a terminal, untransformed answer may stream directly to the user.
	Emit             func(content, reasoning string) error `json:"-"`
	Thinking         string
	Driver           string
	ModelName        string
	APIKey           string `json:"-"`
	BaseURL          string
	Messages         []schema.Message
	Temperature      *float64
	MaxTokens        *int
	TopP             *float64
	PresencePenalty  *float64
	FrequencyPenalty *float64
}

type Response struct {
	Content  string
	Thinking string
	Model    string
	Stopped  bool
	Tokens   int
}

var registry struct {
	sync.RWMutex
	current Invoker
}

func SetDefaultInvoker(invoker Invoker) {
	registry.Lock()
	defer registry.Unlock()
	registry.current = invoker
}

func DefaultInvoker() Invoker {
	registry.RLock()
	defer registry.RUnlock()
	return registry.current
}

type invokerKey struct{}

func WithInvoker(ctx context.Context, invoker Invoker) context.Context {
	if invoker == nil {
		return ctx
	}
	return context.WithValue(ctx, invokerKey{}, invoker)
}

func InvokerFor(ctx context.Context) Invoker {
	if invoker, ok := ctx.Value(invokerKey{}).(Invoker); ok {
		return invoker
	}
	return DefaultInvoker()
}

// Complete runs a private planning turn. No terminal deltas are emitted and
// a missing model, canceled stream or empty answer cannot imply consent.
func Complete(ctx context.Context, db *gorm.DB, modelName string, messages []schema.Message, limit int) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	inv := InvokerFor(ctx)
	if inv == nil || strings.TrimSpace(modelName) == "" || limit < 1 || len(messages) == 0 {
		return "", errors.New("planning requires an authorized chat model and budget")
	}
	temperature := 0.1
	out, err := inv.Invoke(ctx, db, Request{ModelName: modelName, Messages: messages, MaxTokens: &limit, Temperature: &temperature, Thinking: "disabled"})
	if err != nil {
		return "", err
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if out == nil || strings.TrimSpace(out.Content) == "" {
		return "", errors.New("empty planning response")
	}
	return strings.TrimSpace(out.Content), nil
}
