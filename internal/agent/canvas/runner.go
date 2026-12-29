package canvas

import (
	"context"
	"errors"
	"fmt"
	"runtime/debug"
	"sort"
	"strings"
	"time"

	"github.com/cloudwego/eino/compose"

	"go.uber.org/zap"
	"multirag/internal/agent/runtime"
	"multirag/internal/common"
)

// RunEvent carries serialized output for webhook replies and trace events.
type RunEvent struct {
	Type      string
	Data      string
	MessageID string
	CreatedAt int64
	TaskID    string
	SessionID string
}

// RunResult is the outcome of one invocation. The service stores the
// outcome before sending it to the caller and owns the Redis run lease.
type RunResult struct {
	Status       string
	Event        string
	Data         map[string]any
	InterruptIDs []string
	Messages     []map[string]any
}

// parallelMembers covers explicit groups and the older edge-only DSLs.
// Nested loop output inside a parallel worker belongs to that worker.
func (c *Canvas) parallelMembers() map[string]bool {
	private := make(map[string]bool)
	for id, n := range c.Components {
		if !strings.EqualFold(n.Obj.ComponentName, "Parallel") {
			continue
		}
		members := collectGroupedMembers(c, id)
		if len(members) == 0 {
			members = collectDescendants(c, id)
		}
		for child := range members {
			private[child] = true
		}
	}
	if len(private) > 0 {
		for id := range c.NodeParents {
			for parent, depth := c.NodeParents[id], 0; parent != "" && depth < len(c.NodeParents); parent, depth = c.NodeParents[parent], depth+1 {
				if private[parent] {
					private[id] = true
					break
				}
			}
		}
	}
	return private
}

// TerminalMessageIDs returns the public output order used by both the live
// stream and the committed conversation. Nested messages stay in their scope.
func (c *Canvas) TerminalMessageIDs() []string {
	terminals := []string{}
	private := c.parallelMembers()
	for id, node := range c.Components {
		if !private[id] && c.NodeParents[id] == "" && len(node.Downstream) == 0 && strings.EqualFold(node.Obj.ComponentName, "Message") {
			terminals = append(terminals, id)
		}
	}
	sort.Strings(terminals)
	return terminals
}

// Run invokes the compiled workflow with its persisted checkpoint key.
func Run(ctx context.Context, compiled *CompiledCanvas, graph *Canvas, state *CanvasState, runID string, input map[string]any) (result RunResult) {
	defer func() {
		if rec := recover(); rec != nil {
			common.Error("canvas runner PANIC", nil, zap.String("run", runID), zap.String("panic_type", fmt.Sprintf("%T", rec)), zap.ByteString("stack", debug.Stack()))
			result = RunResult{Status: "failed", Event: "error", Data: map[string]any{"message": "Agent execution failed."}}
		}
	}()
	defer graph.Close()
	_, runErr := compiled.Workflow.Invoke(ctx, input, compose.WithCheckPointID(runID))
	data := map[string]any{}
	event := "workflow_finished"
	switch {
	case IsInterruptError(runErr):
		contexts := ExtractInterruptContexts(runErr)
		common.Info("canvas runner interrupt", zap.String("run", runID), zap.Int("contexts", len(contexts)))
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
		common.Debug("RunAgent invoke err", zap.String("run", runID), zap.String("type", fmt.Sprintf("%T", runErr)))
		result.Status = "failed"
		event = "error"
		data["message"] = "Agent execution failed."
		if errors.Is(runErr, context.Canceled) || errors.Is(runErr, context.DeadlineExceeded) {
			result.Status = "cancelled"
			event = "cancelled"
		}
	default:
		result.Status = "succeeded"
		for _, id := range graph.TerminalMessageIDs() {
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
type messageEmittersKey struct{}
type canvasEmittersKey struct{}

// RepeatedMessageIDs selects explicit Message nodes that can complete before
// an interruption or before the outer workflow's last node. Parallel helpers
// remain private. Older ungrouped DSLs encode Loop membership with edges.
func (c *Canvas) RepeatedMessageIDs() map[string]bool {
	ids := make(map[string]bool)
	for id, node := range c.Components {
		if strings.EqualFold(node.Obj.ComponentName, "Message") && len(node.Downstream) > 0 && c.NodeParents[id] == "" {
			ids[id] = true
		}
		if strings.EqualFold(node.Obj.ComponentName, "Loop") {
			for child := range collectLoopMembers(c, id) {
				if strings.EqualFold(c.Components[child].Obj.ComponentName, "Message") {
					ids[child] = true
				}
			}
		}
	}
	for id := range c.parallelMembers() {
		delete(ids, id)
	}
	return ids
}

// WithCanvasMessageEmitters scopes nonterminal messages by node identity.
func WithCanvasMessageEmitters(ctx context.Context, emitters map[string]runtime.CanvasMessageEmitter) context.Context {
	return context.WithValue(ctx, canvasEmittersKey{}, emitters)
}

// WithMessageEmitters scopes each live answer to its producer. In particular,
// parallel branches must not share a last-writer-wins emission flag.
func WithMessageEmitters(ctx context.Context, emitters map[string]runtime.MessageEmitter) context.Context {
	return context.WithValue(ctx, messageEmittersKey{}, emitters)
}

// WithRunMeta installs the request's event sink for nodes at every nesting level.
func WithRunMeta(ctx context.Context, emit func(string, map[string]any)) context.Context {
	return context.WithValue(ctx, runMetaKey{}, emit)
}

// nodeInputs captures public scalar inputs before invocation. Nested values can
// contain canvas checkpoints, file bodies, webhook headers or tool credentials.
func nodeInputs(input map[string]any) map[string]any {
	out := map[string]any{}
	for key, value := range input {
		k := strings.ToLower(key)
		if strings.HasPrefix(k, "_") || strings.HasPrefix(k, "env.") || strings.HasSuffix(k, "@download") || strings.HasSuffix(k, "@download_info") {
			continue
		}
		switch k {
		case "state", "user_id", "tenant_id", "webhook_payload", "files", "headers", "content", "audio", "download", "download_info", "system_prompt", "reasoning_content":
			continue
		}
		if strings.Contains(k, "token") || strings.Contains(k, "secret") || strings.Contains(k, "password") || strings.Contains(k, "key") || strings.Contains(k, "auth") || strings.Contains(k, "cookie") {
			continue
		}
		switch value.(type) {
		case nil, string, bool, int, int64, float64:
			out[key] = value
		}
	}
	return out
}

// emitNodeEvent checks the same representation used by SSE and webhooks.
// A diagnostic value must not truncate delivery of the following answer.
func emitNodeEvent(emit func(string, map[string]any), event string, data map[string]any) {
	if _, err := runtime.SafeJSONMarshal(data); err != nil {
		data = map[string]any{
			"component_id":   data["component_id"],
			"component_name": data["component_name"],
			"component_type": data["component_type"],
		}
	}
	emit(event, data)
}

func withNodeEvents(id, name string, body nodeBodyFn) nodeBodyFn {
	return func(ctx context.Context, input map[string]any) (map[string]any, error) {
		ctx = runtime.WithNodeID(ctx, id)
		messages, _ := ctx.Value(canvasEmittersKey{}).(map[string]runtime.CanvasMessageEmitter)
		if sink := messages[id]; sink != nil {
			ctx = runtime.WithCanvasMessageEmitter(ctx, sink)
		}
		emitters, _ := ctx.Value(messageEmittersKey{}).(map[string]runtime.MessageEmitter)
		if sink := emitters[id]; sink != nil {
			ctx = runtime.WithMessageEmitter(ctx, sink)
		}
		emit, _ := ctx.Value(runMetaKey{}).(func(string, map[string]any))
		if emit == nil {
			return body(ctx, input)
		}
		common.Debug("node_started", zap.String("cpnID", id), zap.String("componentName", name))
		started := time.Now()
		inputs := nodeInputs(input)
		emitNodeEvent(emit, "node_started", map[string]any{"inputs": inputs, "component_id": id, "component_name": name, "component_type": name, "created_at": started.Unix()})
		out, err := body(ctx, input)
		data := map[string]any{"inputs": inputs, "component_id": id, "component_name": name, "component_type": name, "created_at": time.Now().Unix(), "elapsed_time": time.Since(started).Seconds()}
		if err != nil {
			if IsInterruptError(err) {
				return out, err
			}
			data["error"] = "Node execution failed."
		} else if strings.EqualFold(name, "Message") {
			data["outputs"] = map[string]any{"content": out["content"]}
		}
		if err == nil && strings.EqualFold(name, "LLM") && out["structured"] != nil {
			data["outputs"] = map[string]any{"structured": out["structured"]}
		}
		emitNodeEvent(emit, "node_finished", data)
		return out, err
	}
}
