package service

import (
	"encoding/json"
	"testing"

	"multirag/internal/agent/canvas"
)

func TestAgentSavePermission(t *testing.T) {
	for _, permission := range []string{" ", "private", "all", "member"} {
		if _, err := validateAgentSave(&SaveAgentRequest{Permission: &permission}, false); err == nil {
			t.Fatalf("accepted invalid permission %q", permission)
		}
	}
	for input, expected := range map[string]string{" TEAM ": "team", " Me ": "me"} {
		request := &SaveAgentRequest{Permission: &input}
		if _, err := validateAgentSave(request, false); err != nil || *request.Permission != expected || request.DSL != nil {
			t.Fatal("failed to normalize permission without touching the draft", err)
		}
	}
}

func TestAgentHistoryRenderingMatchesPythonShapes(t *testing.T) {
	user := renderUserHistoryValue(map[string]any{"content": "你好<&>", "count": 2})
	if user != `{"content":"你好<&>","count":2}` {
		t.Fatal(user)
	}
	assistant := pythonHistoryRepr(map[string]any{"content": "it's ready\nnext", "ok": true})
	if assistant != `{'content': 'it\'s ready\nnext', 'ok': True}` {
		t.Fatal(assistant)
	}
}

func TestPersistedAgentDSLRecordsHistoryWithoutTemporaryMedia(t *testing.T) {
	raw := json.RawMessage(`{"components":{},"globals":{"env.counter":3,"exact":9007199254740993,"sys.files":["stale"]}}`)
	graph := &canvas.Canvas{Globals: map[string]any{"env.counter": 3, "exact": json.Number("9007199254740993"), "sys.files": []any{"stale"}, "sys.user_id": "spoof", "sys.conversation_turns": json.Number("8")}}
	state := canvas.NewCanvasState("run", "canvas")
	state.SetSys("user_id", "user")
	prepareAgentTurn(state, graph, &agentExecutionRecord{SessionID: "session", Input: map[string]any{"query": "hello"}}, &AgentRunRequest{Query: "hello"})
	state.SetSys("files", []any{"ephemeral"})
	state.SetEnv("counter", 4)
	next, err := persistedAgentDSL(raw, state, []map[string]any{{"content": "ready", "audio": "secret", "reasoning": "private"}})
	if err != nil {
		t.Fatal(err)
	}
	dsl, err := decodeAgentDSL(next)
	if err != nil {
		t.Fatal(err)
	}
	g := dsl["globals"].(map[string]any)
	if g["env.counter"] != json.Number("4") || g["exact"] != json.Number("9007199254740993") || g["sys.user_id"] != "user" || g["sys.conversation_turns"] != json.Number("9") || len(g["sys.files"].([]any)) != 0 {
		t.Fatal(g)
	}
	history := dsl["history"].([]any)
	if len(history) != 2 || history[0].([]any)[1] != "hello" {
		t.Fatal(history)
	}
	payload := history[1].([]any)[1].(map[string]any)
	if len(payload) != 2 || payload["content"] != "ready" || len(payload["downloads"].([]any)) != 0 {
		t.Fatal(payload)
	}
	if g["sys.history"].([]any)[1] != "assistant: {'content': 'ready', 'downloads': []}" {
		t.Fatal(g)
	}
	if graph.Globals["env.counter"] != 3 || graph.Globals["sys.files"].([]any)[0] != "stale" {
		t.Fatal("input graph mutated")
	}
}
