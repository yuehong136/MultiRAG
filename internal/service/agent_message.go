package service

import (
	"context"
	"errors"
	"maps"
	"strings"
	"sync"

	"multirag/internal/agent/canvas"
	"multirag/internal/agent/component"
	"multirag/internal/agent/runtime"
)

// AgentMessageText is the text representation used by persisted sessions and
// consumers without a reasoning-event protocol, including OpenAI compatibility.
func AgentMessageText(data map[string]any) string {
	text, _ := data["content"].(string)
	switch {
	case data["start_to_think"] == true:
		return "<think>" + text
	case data["end_to_think"] == true:
		return "</think>" + text
	default:
		return text
	}
}

// agentMessage owns one terminal's ordered deltas. The public prefix may be
// sent while the model is running. References, remaining text and message_end
// wait for successful finalization of the run lease and conversation.
type agentMessage struct {
	id, source, prefix    string
	emit                  func(string, map[string]any)
	raw, history, leading strings.Builder
	parser                ThinkStreamState
	thinking              bool
	started               bool
	held                  bool
	tail                  []map[string]any
}

func (m *agentMessage) frame(data map[string]any) {
	data["component_id"] = m.id
	m.history.WriteString(AgentMessageText(data))
	if m.emit != nil {
		m.emit("message", data)
	} else {
		m.tail = append(m.tail, data)
	}
}

func (m *agentMessage) setThinking(thinking bool) {
	if m.thinking == thinking {
		return
	}
	key := "end_to_think"
	if thinking {
		key = "start_to_think"
	}
	m.frame(map[string]any{"content": "", key: true})
	m.thinking = thinking
}

func (m *agentMessage) text(text string, thinking bool) {
	if text == "" {
		return
	}
	m.setThinking(thinking)
	m.frame(map[string]any{"content": text})
}

func (m *agentMessage) delta(content, reasoning string) {
	if content == "" && reasoning == "" {
		return
	}
	// A raw JSON download descriptor is filtered by Message.Invoke. Only
	// buffer the leading whitespace until we can classify the first token.
	if !m.held && m.raw.Len() == 0 && content != "" {
		first := strings.TrimSpace(m.prefix + content)
		switch {
		case first == "":
			m.leading.WriteString(content)
			content = ""
		case first[0] == '{' || first[0] == '[':
			m.held = true
		case m.leading.Len() != 0:
			content = m.leading.String() + content
			m.leading.Reset()
		}
	}
	if m.held {
		if m.started {
			m.text(reasoning, true)
		}
		return
	}
	if content == "" && reasoning == "" {
		return
	}
	if !m.started {
		m.started = true
		m.raw.WriteString(m.prefix)
		m.parser.feedSections(m.prefix, m.text)
	}
	m.text(reasoning, true)
	m.raw.WriteString(content)
	m.parser.feedSections(content, m.text)
}

// Render the unsent suffix exactly once. A repeated variable is deliberate
// template text. Comparing only the prefix keeps repeated tokens intact.
func (m *agentMessage) finish(rendered string, state *canvas.CanvasState) error {
	m.emit = nil
	suffix, ok := strings.CutPrefix(rendered, m.raw.String())
	if !ok {
		return errors.New("stream does not match the rendered message")
	}
	if !m.started && m.source != "" && state != nil {
		// A non-streaming provider or a post-processed answer (e.g. grounding).
		reasoning, _ := state.GetVar(m.source + "@thinking")
		if thought, _ := reasoning.(string); thought != "" {
			if rest, found := strings.CutPrefix(suffix, m.prefix); found {
				m.parser.feedSections(m.prefix, m.text)
				suffix = rest
			}
			m.text(thought, true)
		}
	}
	m.parser.feedSections(suffix, m.text)
	m.text(m.parser.pending, m.parser.depth > 0)
	m.parser.Finish()
	m.setThinking(false)
	if !m.started && len(m.tail) == 0 {
		m.frame(map[string]any{"content": ""})
	}
	return nil
}

type agentDelivery struct {
	// Serialize delivery without holding the state lock during external callbacks.
	sendMu      sync.Mutex
	mu          sync.Mutex
	closed      bool
	targets     map[string]*agentMessage
	repeated    map[string]bool
	occurrences []*agentMessage
	outputs     []map[string]any
}

// deliver commits each set of related deltas atomically before publishing it.
// A reader can inspect the current state even while a slow client is receiving.
func (d *agentDelivery) deliver(ctx context.Context, emit func(string, map[string]any), stage func() ([]map[string]any, error)) error {
	d.sendMu.Lock()
	defer d.sendMu.Unlock()
	frames, err := func() ([]map[string]any, error) {
		d.mu.Lock()
		defer d.mu.Unlock()
		if d.closed {
			return nil, context.Canceled
		}
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		return stage()
	}()
	if err != nil {
		return err
	}
	for _, frame := range frames {
		if err := ctx.Err(); err != nil {
			return err
		}
		emit("message", frame)
	}
	return ctx.Err()
}

// Select only a single-use, direct source of a terminal Message. A model
// consumed by a branch, a tool or a transformation is not public output.
// Terminal order matches canvas.Run: later siblings wait for earlier ones.
func newAgentDelivery(ctx context.Context, graph *canvas.Canvas, live bool, emit func(string, map[string]any)) (context.Context, *agentDelivery) {
	d := &agentDelivery{targets: make(map[string]*agentMessage), repeated: graph.RepeatedMessageIDs()}
	sinks := make(map[string]runtime.CanvasMessageEmitter, len(d.repeated))
	for id := range d.repeated {
		sinks[id] = func(message map[string]any) error {
			return d.deliver(ctx, emit, func() ([]map[string]any, error) {
				// One target per invocation. Equal consecutive answers are intentional.
				target := &agentMessage{id: id}
				rendered, _ := message["content"].(string)
				if err := target.finish(rendered, nil); err != nil {
					return nil, err
				}
				message["component_id"] = id
				message["content"] = target.history.String()
				d.occurrences = append(d.occurrences, target)
				d.outputs = append(d.outputs, message)
				if !live {
					return nil, nil
				}
				frames := target.tail
				target.tail = nil
				return frames, nil
			})
		}
	}
	ctx = canvas.WithCanvasMessageEmitters(ctx, sinks)
	for index, id := range graph.TerminalMessageIDs() {
		if d.repeated[id] {
			continue
		}
		terminal := graph.Components[id]
		if len(terminal.Upstream) != 1 {
			continue
		}
		source := terminal.Upstream[0]
		node := graph.Components[source]
		if graph.NodeParents[source] != "" || len(node.Downstream) != 1 || node.Downstream[0] != id || (!strings.EqualFold(node.Obj.ComponentName, "Agent") && !strings.EqualFold(node.Obj.ComponentName, "LLM")) {
			continue
		}
		prefix, ok := component.MessageStreamPrefix(terminal.Obj.Params, source)
		if !ok {
			continue
		}
		target := &agentMessage{id: id, source: source, prefix: prefix}
		d.targets[id] = target
		if live && index == 0 {
			var pending []map[string]any
			target.emit = func(_ string, frame map[string]any) {
				pending = append(pending, frame)
			}
			sink := func(content, reasoning string) error {
				return d.deliver(ctx, emit, func() ([]map[string]any, error) {
					target.delta(content, reasoning)
					frames := pending
					pending = nil
					return frames, nil
				})
			}
			ctx = canvas.WithMessageEmitters(ctx, map[string]runtime.MessageEmitter{source: sink})
		}
	}
	return ctx, d
}

func (d *agentDelivery) complete(result *canvas.RunResult, state *canvas.CanvasState) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.closed = true
	if result.Status != "succeeded" && result.Status != "waiting" {
		return nil
	}
	terminals := result.Messages
	result.Messages = d.outputs
	for _, message := range terminals {
		id, _ := message["component_id"].(string)
		if d.repeated[id] {
			continue
		}
		result.Messages = append(result.Messages, message)
		target := d.targets[id]
		if target == nil {
			target = &agentMessage{id: id}
			d.targets[id] = target
		}
		rendered, _ := message["content"].(string)
		if err := target.finish(rendered, state); err != nil {
			return err
		}
		message["content"] = target.history.String()
	}
	if result.Status == "waiting" && len(result.Messages) > 0 {
		if spec, ok := result.Data["input_spec"].(map[string]any); ok {
			result.Messages[len(result.Messages)-1]["runtime_pause"] = map[string]any{"inputs": spec["inputs"], "tips": spec["tips"], "answer_completed": true}
		}
	}
	for _, target := range d.targets {
		if target.started && target.emit != nil {
			return errors.New("streamed message is missing from the completed run")
		}
	}
	return nil
}

func (d *agentDelivery) publish(messages []map[string]any, reference map[string]any, emit func(string, map[string]any)) {
	for i, message := range messages {
		id, _ := message["component_id"].(string)
		target := d.targets[id]
		if i < len(d.occurrences) {
			target = d.occurrences[i]
		}
		end := maps.Clone(message)
		delete(end, "content")
		delete(end, "runtime_pause")
		if reference != nil {
			end["reference"] = reference
		}
		for i, frame := range target.tail {
			if i == 0 {
				maps.Copy(frame, end)
			}
			emit("message", frame)
		}
		emit("message_end", end)
	}
}
