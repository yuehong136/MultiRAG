package service

import (
	"context"
	"strings"
	"testing"

	"multirag/internal/agent/canvas"
)

func TestAgentMessageInlineThinkingAtEverySplit(t *testing.T) {
	const full = "start<think>一<think>二</think>三</think>final<think>more"
	const want = "start<think>一二三</think>final<think>more</think>"
	for i := range full {
		var wire strings.Builder
		m := agentMessage{id: "answer", emit: func(event string, frame map[string]any) {
			if event != "message" || frame["component_id"] != "answer" {
				t.Fatal(event, frame)
			}
			wire.WriteString(AgentMessageText(frame))
		}}
		m.delta(full[:i], "")
		m.delta(full[i:], "")
		if err := m.finish(full, nil); err != nil {
			t.Fatal(err)
		}
		for _, data := range m.tail {
			wire.WriteString(AgentMessageText(data))
		}
		if got := wire.String(); got != want || m.history.String() != want {
			t.Fatalf("split %d: wire=%q history=%q", i, got, m.history.String())
		}
	}
}

func TestAgentMessageLivePrefixAndRepeatedVariable(t *testing.T) {
	var events []AgentRunEvent
	sink := func(name string, data map[string]any) {
		events = append(events, AgentRunEvent{Event: name, Data: data})
	}
	m := &agentMessage{id: "answer", source: "producer", prefix: "A[", emit: sink}
	d := agentDelivery{targets: map[string]*agentMessage{"answer": m}}
	m.delta("", "plan")
	m.delta("x", " more")
	m.delta("x", "")
	text := func() string {
		var out strings.Builder
		for _, ev := range events {
			if ev.Event == "message" {
				out.WriteString(AgentMessageText(ev.Data))
			}
		}
		return out.String()
	}
	if text() != "A[<think>plan more</think>xx" {
		t.Fatal(text())
	}
	result := canvas.RunResult{Status: "succeeded", Messages: []map[string]any{{"component_id": "answer", "content": "A[xx]/xx", "audio_error": "no voice"}}}
	if err := d.complete(&result, nil); err != nil {
		t.Fatal(err)
	}
	if text() != "A[<think>plan more</think>xx" {
		t.Fatal("published suffix before commit")
	}
	const want = "A[<think>plan more</think>xx]/xx"
	if got, _ := agentTurnContent(result.Messages); got != want {
		t.Fatal(got)
	}
	d.publish(result.Messages, map[string]any{"chunks": []string{"source"}}, sink)
	end := events[len(events)-1]
	if text() != want || end.Event != "message_end" || end.Data["reference"] == nil || end.Data["audio_error"] != "no voice" || end.Data["content"] != nil {
		t.Fatal(events)
	}
}

func TestAgentMessageDeferredDisplayAndTerminalErrors(t *testing.T) {
	state := canvas.NewCanvasState("run", "task")
	state.SetVar("llm", "thinking", "first")
	m := agentMessage{id: "answer", source: "llm", prefix: "answer="}
	if err := m.finish("answer=ok", state); err != nil || m.history.String() != "answer=<think>first</think>ok" {
		t.Fatal(m.history.String(), err)
	}
	descriptor := agentMessage{id: "download", emit: func(string, map[string]any) { t.Fatal("raw download escaped the renderer") }}
	descriptor.delta("  ", "")
	descriptor.delta(`{"doc_id":"private"`, "")
	descriptor.delta(`}`, "")
	if err := descriptor.finish("", state); err != nil || descriptor.history.Len() != 0 {
		t.Fatal(err)
	}
	changed := agentMessage{id: "changed", emit: func(string, map[string]any) {}}
	changed.delta("partial", "")
	if err := changed.finish("rewritten", state); err == nil {
		t.Fatal("committed a mismatched answer")
	}
	failed := agentDelivery{targets: map[string]*agentMessage{"answer": &m}}
	if err := failed.complete(&canvas.RunResult{Status: "failed"}, state); err != nil || !failed.closed {
		t.Fatal(err)
	}
}

func TestAgentMessageDeliveryIsScoped(t *testing.T) {
	graph := &canvas.Canvas{Components: map[string]canvas.CanvasComponent{
		"llm":    {Obj: canvas.CanvasComponentObj{ComponentName: "LLM"}, Downstream: []string{"answer"}},
		"answer": {Obj: canvas.CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "{llm@content}"}}, Upstream: []string{"llm"}},
	}}
	ctx := t.Context()
	_, d := newAgentDelivery(ctx, graph, true, func(string, map[string]any) {})
	if d.targets["answer"] == nil || d.targets["answer"].emit == nil {
		t.Fatal("no live target")
	}
	_, buffered := newAgentDelivery(ctx, graph, false, nil)
	if buffered.targets["answer"] == nil || buffered.targets["answer"].emit != nil {
		t.Fatal("buffered output went live")
	}
	graph.Components["llm"] = canvas.CanvasComponent{Obj: canvas.CanvasComponentObj{ComponentName: "LLM"}, Downstream: []string{"answer", "gate"}}
	_, hidden := newAgentDelivery(ctx, graph, true, func(string, map[string]any) { t.Fatal("fanout leaked") })
	if len(hidden.targets) != 0 {
		t.Fatal("a shared producer may be hidden by another branch")
	}
	d.targets["answer"].delta("partial", "")
	if err := d.complete(&canvas.RunResult{Status: "succeeded"}, nil); err == nil {
		t.Fatal("committed a lost partial answer")
	}
}

func TestAgentMessagePreservesLeadingSpaceBeforeLiveContent(t *testing.T) {
	var visible strings.Builder
	m := agentMessage{id: "answer", emit: func(_ string, frame map[string]any) { visible.WriteString(AgentMessageText(frame)) }}
	m.delta(" ", "")
	m.delta("\n", "")
	m.delta("hello", "")
	if visible.String() != " \nhello" {
		t.Fatalf("late or changed content: %q", visible.String())
	}
	if err := m.finish(" \nhello!", nil); err != nil || m.history.String() != " \nhello!" {
		t.Fatal(m.history.String(), err)
	}
}

func TestAgentDeliveryCallbackObservesCommittedMessageWithoutStateLock(t *testing.T) {
	graph := &canvas.Canvas{Version: 1, Components: map[string]canvas.CanvasComponent{
		"begin": {Obj: canvas.CanvasComponentObj{ComponentName: "Begin", Params: map[string]any{}}, Downstream: []string{"first"}},
		"first": {Obj: canvas.CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "same"}}, Upstream: []string{"begin"}, Downstream: []string{"last"}},
		"last":  {Obj: canvas.CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "same"}}, Upstream: []string{"first"}},
	}}
	defer graph.Close()
	ctx := canvas.WithState(t.Context(), canvas.NewCanvasState("run", "task"))
	comp, err := canvas.Compile(ctx, graph)
	if err != nil {
		t.Fatal(err)
	}
	var d *agentDelivery
	var visible []string
	ctx, d = newAgentDelivery(ctx, graph, true, func(name string, data map[string]any) {
		if !d.mu.TryLock() {
			t.Error("callback cannot read delivery state while publishing")
			return
		}
		defer d.mu.Unlock()
		if d.closed || len(d.outputs) != 1 || d.outputs[0]["content"] != "same" {
			t.Errorf("inconsistent delivery state: %+v", d.outputs)
		}
		visible = append(visible, AgentMessageText(data))
	})
	if _, err := comp.Workflow.Invoke(ctx, map[string]any{"query": "go"}); err != nil {
		t.Fatal(err)
	}
	if len(visible) != 1 || visible[0] != "same" {
		t.Fatalf("expected one live message, got %v", visible)
	}
	result := canvas.RunResult{Status: "succeeded", Messages: []map[string]any{{"component_id": "last", "content": "same"}}}
	if err := d.complete(&result, nil); err != nil {
		t.Fatal(err)
	}
	var endings int
	d.publish(result.Messages, nil, func(event string, data map[string]any) {
		if event == "message" {
			visible = append(visible, AgentMessageText(data))
		} else if event == "message_end" {
			endings++
		}
	})
	if len(visible) != 2 || visible[1] != "same" || endings != 2 {
		t.Fatalf("identical intentional messages were not delivered once each: %v, endings=%d", visible, endings)
	}
}

func TestAgentDeliveryCancelledCallbackStopsLaterFrames(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	d := agentDelivery{}
	var seen int
	emit := func(_ string, _ map[string]any) {
		seen++
		cancel()
	}
	batch := func() ([]map[string]any, error) {
		return []map[string]any{{"start_to_think": true}, {"content": "never"}}, nil
	}
	if err := d.deliver(ctx, emit, batch); err != context.Canceled || seen != 1 {
		t.Fatalf("delivery after cancellation: seen=%d err=%v", seen, err)
	}
	if err := d.complete(&canvas.RunResult{Status: "cancelled"}, nil); err != nil {
		t.Fatal(err)
	}
	if err := d.deliver(t.Context(), emit, batch); err != context.Canceled || seen != 1 {
		t.Fatalf("late callback accepted: seen=%d err=%v", seen, err)
	}
}
