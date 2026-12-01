package canvas

import (
	"context"
	"errors"
	"sort"
	"strings"

	"github.com/cloudwego/eino/compose"
)

// RunResult is the outcome of one invocation. The service stores the
// outcome before sending it to the caller and owns the Redis run lease.
type RunResult struct {
	Status       string
	Event        string
	Data         map[string]any
	InterruptIDs []string
	Messages     []map[string]any
}

// Run invokes the compiled workflow with its persisted checkpoint key.
func Run(ctx context.Context, compiled *CompiledCanvas, graph *Canvas, state *CanvasState, runID string, input map[string]any) RunResult {
	_, runErr := compiled.Workflow.Invoke(ctx, input, compose.WithCheckPointID(runID))
	data := map[string]any{}
	event := "workflow_finished"
	result := RunResult{}
	switch {
	case IsInterruptError(runErr):
		contexts := ExtractInterruptContexts(runErr)
		if len(contexts) == 1 && contexts[0] != nil {
			result.Status = "waiting"
			result.InterruptIDs = []string{contexts[0].ID}
			event = "waiting_for_user"
			data["interrupt_id"] = contexts[0].ID
			data["input_spec"] = contexts[0].Info
		} else {
			result.Status = "failed"
			event = "error"
			data["message"] = "Multiple interrupts are not supported by this execution API."
		}
	case runErr != nil:
		result.Status = "failed"
		event = "error"
		data["message"] = "Agent execution failed."
		if errors.Is(runErr, context.Canceled) || errors.Is(runErr, context.DeadlineExceeded) {
			result.Status = "cancelled"
			event = "cancelled"
		}
	default:
		result.Status = "succeeded"
		terminals := []string{}
		for id, node := range graph.Components {
			if len(node.Downstream) == 0 && strings.EqualFold(node.Obj.ComponentName, "Message") {
				terminals = append(terminals, id)
			}
		}
		sort.Strings(terminals)
		for _, id := range terminals {
			if value, err := state.GetVar(id + "@content"); err == nil {
				if content, ok := value.(string); ok {
					message := map[string]any{"content": content, "component_id": id}
					for _, key := range []string{"audio", "audio_error", "downloads", "memory_error"} {
						if v, err := state.GetVar(id + "@" + key); err == nil && v != nil {
							message[key] = v
						}
					}
					result.Messages = append(result.Messages, message)
				}
			}
		}
	}
	result.Event, result.Data = event, data
	return result
}
