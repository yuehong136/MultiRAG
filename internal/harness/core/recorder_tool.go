package core

import (
	"context"
	"encoding/json"
	"time"

	"multirag/internal/harness/core/schema"
	"multirag/internal/harness/events"
)

// NewEventRecorderToolMiddleware creates a ToolInvokeMiddleware that records
// every tool invocation to the EventRecorder found in the context.
//
// Usage:
//
//	cfg := &ReActConfig[*schema.Message]{
//	    ToolsConfig: &ToolsNodeConfig{
//	        ToolInvokeMiddlewares: []ToolInvokeMiddleware{
//	            NewEventRecorderToolMiddleware(),
//	        },
//	    },
//	}
//	ctx = events.ContextWithRecorder(ctx, recorder)
func NewEventRecorderToolMiddleware() ToolInvokeMiddleware {
	return func(next InvokeTool) InvokeTool {
		return func(ctx context.Context, ictx *ToolInvocationContext) (*schema.ToolResult, error) {
			rec := events.RecorderFromContext(ctx)
			if rec == nil {
				return next(ctx, ictx)
			}
			ictx.mu.Lock()
			before := ictx.retries
			ictx.mu.Unlock()

			start := time.Now()
			result, err := next(ctx, ictx)
			durMs := time.Since(start).Milliseconds()

			ictx.mu.Lock()
			retries := ictx.retries - before
			ictx.mu.Unlock()

			// Extract tool arguments as map (parse from JSON string).
			var args map[string]any
			if ictx.Arguments != nil && ictx.Arguments.Arguments != "" {
				if err := json.Unmarshal([]byte(ictx.Arguments.Arguments), &args); err != nil {
					rec.RecordError(ctx, "invalid tool arguments")
					args = nil
				}
			}

			errStr := ""
			if err != nil {
				errStr = err.Error()
			} else if result != nil && result.Error != "" {
				errStr = result.Error
			}

			rec.RecordToolCall(ctx, ictx.Name, args, result, durMs, retries, errStr)
			return result, err
		}
	}
}
