package canvas

import (
	"context"
	"errors"
	"sort"
	"strings"
	"time"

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
	ctx = context.WithValue(ctx, initialQueryStateKey{}, state)
	_, runErr := compiled.Workflow.Invoke(ctx, input, compose.WithCheckPointID(runID))
	data := map[string]any{}
	event := "workflow_finished"
	result := RunResult{}
	switch {
	case IsInterruptError(runErr):
		contexts := ExtractInterruptContexts(runErr)
		specs := map[string]any{}
		for _, item := range contexts {
			for cur := item; cur != nil; cur = cur.Parent {
				spec, ok := cur.Info.(map[string]any)
				if ok && spec["kind"] == "user_fill_up" && cur.ID != "" {
					specs[cur.ID] = spec
				}
			}
		}
		for id := range specs {
			result.InterruptIDs = append(result.InterruptIDs, id)
		}
		sort.Strings(result.InterruptIDs)
		if len(result.InterruptIDs) > 0 {
			result.Status = "waiting"
			event = "waiting_for_user"
			first := result.InterruptIDs[0]
			data["interrupt_id"] = first
			data["input_spec"] = specs[first]
			if len(result.InterruptIDs) > 1 {
				data["interrupts"] = specs
			}
		} else {
			result.Status = "failed"
			event = "error"
			data["message"] = "Agent interrupted without a resumable input."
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
			if graph.NodeParents[id] == "" && len(node.Downstream) == 0 && strings.EqualFold(node.Obj.ComponentName, "Message") {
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

type runMetaKey struct{}

// WithRunMeta installs the request's event sink for nodes at every nesting level.
func WithRunMeta(ctx context.Context, emit func(string, map[string]any)) context.Context {
	return context.WithValue(ctx, runMetaKey{}, emit)
}

func withNodeEvents(id, name string, body nodeBodyFn) nodeBodyFn {
	return func(ctx context.Context, input map[string]any) (map[string]any, error) {
		emit, _ := ctx.Value(runMetaKey{}).(func(string, map[string]any))
		if emit == nil {
			return body(ctx, input)
		}
		started := time.Now()
		emit("node_started", map[string]any{"component_id": id, "component_name": name, "component_type": name, "created_at": started.Unix()})
		out, err := body(ctx, input)
		data := map[string]any{"component_id": id, "component_name": name, "component_type": name, "created_at": time.Now().Unix(), "elapsed_time": time.Since(started).Seconds()}
		if err != nil {
			if IsInterruptError(err) {
				return out, err
			}
			data["error"] = "Node execution failed."
		} else if strings.EqualFold(name, "Message") {
			data["outputs"] = map[string]any{"content": out["content"]}
		}
		emit("node_finished", data)
		return out, err
	}
}
