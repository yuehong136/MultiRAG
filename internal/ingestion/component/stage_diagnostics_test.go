package component

import (
	"errors"
	"fmt"
	"strings"
	"testing"

	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"

	"multirag/internal/common"
	"multirag/internal/ingestion/component/schema"
)

func inspectStageLogs(t *testing.T) *observer.ObservedLogs {
	t.Helper()
	core, entries := observer.New(zap.DebugLevel)
	prior := common.Logger
	common.Logger = zap.New(core)
	t.Cleanup(func() { common.Logger = prior })
	return entries
}

func TestStageDiagnosticsReportCounts(t *testing.T) {
	requireTokenizerPool(t)
	logs := inspectStageLogs(t)
	pc, err := NewParserComponent(nil)
	if err != nil {
		t.Fatal(err)
	}
	doc, err := pc.Invoke(t.Context(), nil, map[string]any{"name": "private-input.txt", "binary": []byte("private-data")})
	if err != nil || len(doc["json"].([]map[string]any)) != 1 {
		t.Fatalf("parse: %v %v", doc, err)
	}
	parser := logs.FilterMessage("parser stage output").All()
	if len(parser) != 1 || parser[0].ContextMap()["json_items"] != int64(1) || parser[0].ContextMap()["output_format"] != "json" {
		t.Fatalf("parser: %v", parser)
	}
	ec, err := NewExtractorComponent(nil)
	if err != nil {
		t.Fatal(err)
	}
	tc, err := NewTokenizerComponent(map[string]any{"search_method": []any{"full_text"}})
	if err != nil {
		t.Fatal(err)
	}
	for _, size := range []int{0, 1} {
		chunks := []map[string]any{{"text": "private-data"}}
		out, err := ec.Invoke(t.Context(), nil, map[string]any{"chunks": chunks[:size]})
		if err != nil {
			t.Fatal(err)
		}
		if _, err = tc.Invoke(t.Context(), nil, out); err != nil {
			t.Fatal(err)
		}
		for _, stage := range []string{"tokenizer stage", "extractor stage"} {
			entries := logs.FilterMessage(stage).All()
			found := len(entries)
			if found != 2*(size+1) || entries[found-2].ContextMap()["input_chunks"] != int64(size) || entries[found-1].ContextMap()["output_chunks"] != int64(size) {
				t.Fatalf("stage %s: %v", stage, entries)
			}
		}
	}
	for _, entry := range logs.All() {
		if strings.Contains(entry.Message, " stage") && (entry.Level != zap.DebugLevel || strings.Contains(fmt.Sprint(entry.ContextMap()), "private-")) {
			t.Errorf("unsafe log: %v", entry)
		}
	}
}

func TestStageDiagnosticsNeverClaimFailedOutputs(t *testing.T) {
	logs := inspectStageLogs(t)
	pc, err := NewParserComponent(nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = pc.Invoke(t.Context(), nil, map[string]any{"name": "broken.docx", "binary": []byte("bad")}); err == nil {
		t.Fatal("expected invalid archive error")
	}
	// A transient failure retries. Provide a terminal response too, so the
	// exhausted test double cannot fabricate an empty success on the retry.
	terminal := errors.New("HTTP 400 private-provider")
	calls := withStubChatInvoker(t, stubResponse{Err: errors.New("generation failed")}, stubResponse{Err: terminal})
	ec := &ExtractorComponent{Param: schema.ExtractorParam{FieldName: "summary", LLMID: "gpt-4o-mini"}}
	inputs := map[string]any{"chunks": []map[string]any{{"text": "private-data"}}, "output_format": "chunks"}
	if out, err := ec.Invoke(t.Context(), nil, inputs); !errors.Is(err, terminal) || out != nil || calls.Calls() != 2 || strings.Contains(err.Error(), "private-provider") {
		t.Fatalf("expected terminal extraction error with no output after a retry, got %v (%d attempts)", err, calls.Calls())
	}
	tc, err := NewTokenizerComponent(map[string]any{"search_method": []any{"embedding"}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = tc.Invoke(t.Context(), nil, inputs); err == nil {
		t.Fatal("expected unconfigured embedding error")
	}
	if logs.FilterMessage("parser stage output").Len() != 0 || logs.FilterFieldKey("output_chunks").Len() != 0 || logs.FilterFieldKey("input_chunks").Len() != 2 {
		t.Fatalf("reported failed stage: %v", logs.All())
	}
}
