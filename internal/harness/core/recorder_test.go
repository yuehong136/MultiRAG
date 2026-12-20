package core

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"testing"
	"time"

	"multirag/internal/harness/core/schema"
	"multirag/internal/harness/events"
)

func TestReActRecorderUsesInvocationContext(t *testing.T) {
	model := &forcedToolModel{toolCalls: []schema.ToolCall{{ID: "1", Function: schema.ToolCallFunction{Name: "search", Arguments: "{\"q\":\"topic\"}"}}}, finalResp: "done", firstCall: true}
	tool := &mockTool{name: "search", desc: "Search"}
	agent := NewReActAgent(&ReActConfig[Message]{
		Model: model, Tools: []Tool{tool},
		Middlewares: []TypedReActMiddleware[Message]{NewEventRecorderModelWrapper[Message]()},
		ToolsConfig: &ToolsNodeConfig{Tools: []Tool{tool}, ToolInvokeMiddlewares: []ToolInvokeMiddleware{NewEventRecorderToolMiddleware()}},
	})
	store := events.NewMemoryEventStore()
	recorder := events.NewEventRecorder(store)
	ctx := events.ContextWithRecorder(t.Context(), recorder)
	drainAgentEvents(t, agent.Run(ctx, &AgentInput{Messages: []Message{schema.UserMessage("query")}}))
	if !tool.executed || recorder.Err() != nil {
		t.Fatal("ReAct tool/recording", recorder.Err())
	}
	rows, err := store.Range(ctx, 0, 0, events.EventFilter{TraceID: recorder.TraceID(), Types: []events.EventType{events.EventToolCallResult, events.EventLLMCallEnd}})
	if err != nil || len(rows) != 3 {
		t.Fatal("missing model or tool invocation", len(rows), err)
	}
	var call events.ToolCallPayload
	var answer events.LLMCallPayload
	if json.Unmarshal(rows[1].Payload, &call) != nil || call.ToolName != "search" || call.Arguments["q"] != "topic" || call.RetryCount != 0 || json.Unmarshal(rows[2].Payload, &answer) != nil || answer.Content != "done" {
		t.Fatal("recorded data", call, answer)
	}
}

func TestRecorderStreamingAndActualRetries(t *testing.T) {
	store := events.NewMemoryEventStore()
	recorder := events.NewEventRecorder(store)
	ctx := events.ContextWithRecorder(t.Context(), recorder)
	model := &mockModel{responses: []string{"answer"}}
	wrapped := BuildModelWrapperChain[Message](model, nil, &ReActConfig[Message]{Middlewares: []TypedReActMiddleware[Message]{NewEventRecorderModelWrapper[Message]()}}, nil)
	reader, err := wrapped.Stream(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	if message, err := reader.Recv(); err != nil || message.Content != "answer" {
		t.Fatal(message, err)
	}
	for range 2 {
		if _, err := reader.Recv(); err != io.EOF {
			t.Fatal(err)
		}
	}
	calls := 0
	invoke := ToolWrapperChain(func(ctx context.Context, ictx *ToolInvocationContext) (*schema.ToolResult, error) {
		calls++
		if calls == 1 {
			return nil, errors.New("transient")
		}
		return &schema.ToolResult{Content: "result"}, nil
	}, NewEventRecorderToolMiddleware(), NewRetryToolMiddleware(nil))
	if _, err := invoke(ctx, &ToolInvocationContext{Name: "tool", RetryConfig: &ToolRetryConfig{MaxAttempts: 4, Backoff: time.Millisecond}}); err != nil {
		t.Fatal(err)
	}
	rows, err := store.Range(ctx, 0, 0, events.EventFilter{})
	if err != nil || len(rows) != 5 || rows[0].Type != events.EventLLMCallStart || rows[1].Type != events.EventLLMCallChunk || rows[2].Type != events.EventLLMCallEnd {
		t.Fatal("stream recording", rows, err)
	}
	var result events.ToolCallPayload
	if json.Unmarshal(rows[4].Payload, &result) != nil || result.RetryCount != 1 || calls != 2 {
		t.Fatal("retry count", calls, result)
	}
}
