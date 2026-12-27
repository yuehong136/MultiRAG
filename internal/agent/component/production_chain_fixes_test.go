package component

import (
	"context"
	"encoding/json"
	"maps"
	"reflect"
	"slices"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agent/canvas"
	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
)

type receiptRetrievalService func(context.Context, agenttool.RetrievalRequest) ([]agenttool.RetrievalChunk, error)

func (f receiptRetrievalService) Search(ctx context.Context, _ *gorm.DB, req agenttool.RetrievalRequest) ([]agenttool.RetrievalChunk, error) {
	return f(ctx, req)
}

func TestRetrieval_AllCanvasAliasesForwardConfiguredScope(t *testing.T) {
	previous := agenttool.GetRetrievalService()
	t.Cleanup(func() { agenttool.SetRetrievalService(previous) })
	var got agenttool.RetrievalRequest
	agenttool.SetRetrievalService(receiptRetrievalService(func(_ context.Context, req agenttool.RetrievalRequest) ([]agenttool.RetrievalChunk, error) {
		got = req
		return []agenttool.RetrievalChunk{{ID: "chunk", Content: "scoped content", DocumentID: "doc"}}, nil
	}))
	state := runtime.NewCanvasState("run", "canvas")
	ctx := runtime.WithState(context.Background(), state)
	for _, name := range []string{"Retrieval", "SearchMyDataset", "search_my_dataset", "search_my_dateset"} {
		node, err := New(name, map[string]any{"kb_ids": []any{"saved-kb"}, "top_n": json.Number("3")})
		if err != nil || node.Name() != "Retrieval" {
			t.Fatalf("factory %q=%v,%v", name, node, err)
		}
		out, err := node.Invoke(ctx, nil, map[string]any{"query": "query"})
		chunks := state.GetRetrievalChunks()
		if err != nil || !strings.Contains(out["formalized_content"].(string), "scoped content") || len(chunks) != 1 ||
			chunks[0]["id"] != "chunk" || !slices.Equal(got.DatasetIDs, []string{"saved-kb"}) || got.TopN != 3 {
			t.Fatalf("%s input=%+v output=%v chunks=%v err=%v", name, got, out, chunks, err)
		}
		if _, err := node.Invoke(ctx, nil, map[string]any{"query": "query", "dataset_ids": []string{"new-kb"}}); err != nil || !slices.Equal(got.DatasetIDs, []string{"new-kb"}) {
			t.Fatalf("%s override input=%+v err=%v", name, got, err)
		}
	}
	if !slices.IsSorted(RegisteredNames()) {
		t.Fatal("component registry names are out of order")
	}
}

func TestExeSQL_V1DSLExactNumbersReachToolDecoder(t *testing.T) {
	params := map[string]any{"database": "fixture", "username": "fixture", "host": "127.0.0.1",
		"port": json.Number("3306"), "top_n": json.Number("50"), "password": "fixture"}
	node, err := New("ExeSQL", params)
	if err != nil || node.Name() != "ExeSQL" {
		t.Fatalf("node=%v err=%v", node, err)
	}
	translated := translateExeSQLParamsToToolShape(params)
	decoded, err := agenttool.NewExeSQLConnParams(translated)
	if err != nil || decoded.DBType != "mysql" || decoded.Port != 3306 || decoded.MaxRecords != 50 {
		t.Fatalf("validation failed: %v", err)
	}
	if !reflect.DeepEqual(translated, translateExeSQLParamsToToolShape(translated)) || params["top_n"] != json.Number("50") {
		t.Fatal("unrepeatable translation")
	}
	for _, key := range []string{"port", "top_n"} {
		for _, value := range []any{float64(3.5), json.Number("2.5")} {
			patched := maps.Clone(params)
			patched[key] = value
			if _, err := New("ExeSQL", patched); err == nil {
				t.Fatalf("fractional %s accepted", key)
			}
		}
	}
}

type canvasSandboxFixture func(context.Context, agenttool.SandboxRequest) (*agenttool.SandboxResponse, error)

func (f canvasSandboxFixture) ExecuteCode(ctx context.Context, req agenttool.SandboxRequest) (*agenttool.SandboxResponse, error) {
	return f(ctx, req)
}

func TestCodeExecUsesDeclaredProgramAndOutputType(t *testing.T) {
	old := agenttool.GetSandboxClient()
	t.Cleanup(func() { agenttool.SetSandboxClient(old) })
	const program = "def main(x): return x"
	agenttool.SetSandboxClient(canvasSandboxFixture(func(ctx context.Context, req agenttool.SandboxRequest) (*agenttool.SandboxResponse, error) {
		if req.Script != program || req.Arguments["x"] != "fixture" {
			t.Fatalf("incorrect declared program or resolved argument")
		}
		return &agenttool.SandboxResponse{StructuredResult: map[string]any{"present": true, "value": "fixture"}}, nil
	}))
	params := map[string]any{"lang": "python", "script": program, "arguments": map[string]any{"x": "source@answer"}}
	inputs := map[string]any{"script": "unconfigured", "state": map[string]map[string]any{"source": {"answer": "fixture"}}}
	for _, kind := range []string{"String", "Integer"} {
		params["outputs"] = map[string]any{"answer": map[string]any{"type": kind}}
		node, err := New("CodeExec", params)
		if err != nil {
			t.Fatal(err)
		}
		out, err := node.Invoke(t.Context(), nil, inputs)
		if kind == "String" && (err != nil || out["answer"] != "fixture" || out["actual_type"] != "String") {
			t.Fatalf("typed result: %v, %v", out, err)
		}
		if kind == "Integer" && (err == nil || out["answer"] != nil) {
			t.Fatalf("bad type accepted: %v", out)
		}
	}
}

func TestRetrievalInitialInputsRespectConfiguredScope(t *testing.T) {
	for _, inputs := range []map[string]any{
		{"query": "UserFillUp: sample Input 合同"},
		{"query": "other", "state": map[string]any{"UserFillUp:KBInput": map[string]any{"kb": "sample", "query": "合同"}}},
		{"query": "合同", "kb": "sample"},
	} {
		inputs["dataset_ids"] = []string{"configured"}
		normalizeLegacyRetrievalInputs(context.Background(), nil, inputs)
		if inputs["query"] != "合同" || !reflect.DeepEqual(inputs["dataset_ids"], []string{"configured"}) {
			t.Fatalf("unexpected inputs: %#v", inputs)
		}
	}
	if id := resolveRetrievalDatasetID(context.Background(), nil, "sample"); id != "" {
		t.Fatalf("unauthenticated lookup exposed %v", id)
	}
}

func TestCodeExecCanvasResolvesNestedSelectorsAndKeepsProgram(t *testing.T) {
	old := agenttool.GetSandboxClient()
	t.Cleanup(func() { agenttool.SetSandboxClient(old) })
	var received []agenttool.SandboxRequest
	agenttool.SetSandboxClient(canvasSandboxFixture(func(_ context.Context, req agenttool.SandboxRequest) (*agenttool.SandboxResponse, error) {
		received = append(received, req)
		return &agenttool.SandboxResponse{StructuredResult: map[string]any{"present": true, "value": "ok"}}, nil
	}))
	args := map[string]any{"num": "sys.query", "nested": []any{"{{ env.test }}", map[string]any{"typed": "env.zero"}, "none", false, "", nil}}
	params := map[string]any{"lang": "python", "script": "fixture {sys.query}", "arguments": args, "outputs": map[string]any{"result": map[string]any{"type": "String"}}}
	original, _ := json.Marshal(params)
	graph := &canvas.Canvas{Components: map[string]canvas.CanvasComponent{
		"begin": {Obj: canvas.CanvasComponentObj{ComponentName: "Begin"}, Downstream: []string{"code"}},
		"code":  {Obj: canvas.CanvasComponentObj{ComponentName: "CodeExec", Params: params}, Upstream: []string{"begin"}},
	}}
	compiled, err := canvas.Compile(t.Context(), graph)
	if err != nil {
		t.Fatal(err)
	}
	state := runtime.NewCanvasState("run", "task")
	state.SetEnv("test", false)
	state.SetEnv("zero", json.Number("0"))
	ctx := runtime.WithState(t.Context(), state)
	if _, err := compiled.Workflow.Invoke(ctx, map[string]any{"query": "532{env.test}"}); err != nil {
		t.Fatal(err)
	}
	want := map[string]any{"num": "532{env.test}", "nested": []any{false, map[string]any{"typed": json.Number("0")}, "none", false, "", nil}}
	if len(received) != 1 || received[0].Script != "fixture {sys.query}" || !reflect.DeepEqual(received[0].Arguments, want) {
		t.Fatalf("canvas request=%+v", received)
	}
	direct, err := New("CodeExec", params)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := direct.Invoke(ctx, nil, map[string]any{"num": false, "nested": nil, "script": "ignored", "state": "ignored"}); err != nil {
		t.Fatal(err)
	}
	if len(received) != 2 || received[1].Script != "fixture {sys.query}" || !reflect.DeepEqual(received[1].Arguments, map[string]any{"num": false, "nested": nil}) {
		t.Fatalf("direct request=%+v", received)
	}
	after, _ := json.Marshal(params)
	if string(after) != string(original) {
		t.Fatal("saved parameters changed")
	}
}
