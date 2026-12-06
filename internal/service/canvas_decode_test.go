package service

import (
	"encoding/json"
	"testing"
)

func TestDecodeSavedPythonCanvasTurns(t *testing.T) {
	const saved = `{"components":{"begin":{"obj":{"component_name":"Begin"}}},"history":[["user","prior question"],["assistant",{"content":"prior answer","private_trace":"unused"}]],"retrieval":[{"chunks":[]},{"chunks":{"k":{"id":"last","content":"chosen","number":9007199254740993}},"doc_aggs":{}}]}`
	graph, err := decodeExecutableCanvas(json.RawMessage(saved))
	if err != nil {
		t.Fatal(err)
	}
	if len(graph.History) != 2 || graph.History[0]["content"] != "prior question" || graph.History[1]["content"] != "prior answer" || graph.History[1]["role"] != "assistant" {
		t.Fatalf("history=%v", graph.History)
	}
	chunks, ok := graph.Retrieval["chunks"].([]any)
	if !ok || len(chunks) != 1 {
		t.Fatal("recent retrieval missing")
	}
	chunk := chunks[0].(map[string]any)
	if chunk["id"] != "last" || chunk["number"] != json.Number("9007199254740993") {
		t.Fatal(chunk)
	}
}
