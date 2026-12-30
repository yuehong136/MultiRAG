package component

import (
	"context"
	"encoding/json"
	"time"

	"github.com/cloudwego/eino/compose"
	"multirag/internal/agent/runtime"
)

// AgentToolInvocation is a private trace. It must never enter workflow outputs,
// the model history or a public event stream.
type AgentToolInvocation struct {
	Path        string          `json:"path"`
	ToolName    string          `json:"tool_name"`
	Arguments   json.RawMessage `json:"arguments,omitempty"`
	Result      string          `json:"result,omitempty"`
	ElapsedTime float64         `json:"elapsed_time"`
	Timestamp   int64           `json:"timestamp,omitempty"`
	Status      string          `json:"status,omitempty"`
}

type invocationRecorderKey struct{}
type invocationPathKey struct{}

type InvocationRecorder func(ctx context.Context, componentID string, call AgentToolInvocation)

func WithInvocationRecorder(ctx context.Context, record InvocationRecorder) context.Context {
	return context.WithValue(ctx, invocationRecorderKey{}, record)
}

// All registered ReAct tools are Eino InvokableTools. Observe the actual call,
// including parallel calls and nested agents, rather than the model's proposal.
func agentInvocationMiddleware(ctx context.Context, name string) []compose.ToolMiddleware {
	record, _ := ctx.Value(invocationRecorderKey{}).(InvocationRecorder)
	id := runtime.NodeID(ctx)
	if record == nil || id == "" {
		return nil
	}
	path, _ := ctx.Value(invocationPathKey{}).(string)
	if path == "" {
		path = name
		if path == "" {
			path = id
		}
	}
	return []compose.ToolMiddleware{{Invokable: func(next compose.InvokableToolEndpoint) compose.InvokableToolEndpoint {
		return func(ctx context.Context, input *compose.ToolInput) (*compose.ToolOutput, error) {
			start := time.Now()
			result, err := next(context.WithValue(ctx, invocationPathKey{}, path+"-->"+input.Name), input)
			if ctx.Err() != nil {
				return result, err
			}
			call := AgentToolInvocation{Path: path, ToolName: input.Name, Timestamp: start.UnixMilli(), ElapsedTime: time.Since(start).Seconds(), Status: "failed"}
			if json.Valid([]byte(input.Arguments)) {
				call.Arguments = json.RawMessage(input.Arguments)
			}
			if err == nil && result != nil {
				call.Result = result.Result
				call.Status = "success"
			}
			record(ctx, id, call)
			return result, err
		}
	}}}
}
