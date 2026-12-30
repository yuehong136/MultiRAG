package knowledgecompile

import (
	"context"
	"errors"
	"slices"
	"testing"

	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

type pairJudge struct{ calls int }

func (j *pairJudge) Chat(ctx context.Context, req kc.ChatRequest) (*kc.ChatResponse, error) {
	j.calls++
	if req.LLMID != "chat" || !req.JSONMode || req.UserPrompt[0] != '[' {
		return nil, errors.New("expected independent indexed comparisons")
	}
	return &kc.ChatResponse{Content: `{"results":[{"index":1,"duplicated":true,"merged":{"name":"South","description":"pole"}},{"index":0,"duplicated":true,"merged":{"name":"North","description":"pole"}}]}`}, ctx.Err()
}

func TestCompilationBatchedProvenance(t *testing.T) {
	values := func(id, template string, vec []float32) kc.Product {
		return kc.Product{ID: id, DocID: id, Variant: kc.VariantStructure, TemplateKind: "structure", Content: `{"name":"` + id + `","description":"pole"}`, Vector: vec,
			Meta: map[string]any{"kind": "entity", "name": id, "compilation_template_ids": []string{template}, "compile_kwd": "list", "source_doc_ids": []string{id}, "source_chunk_ids": []string{"chunk-" + id}}}
	}
	first, second := []float32{1, 0}, []float32{0, 1}
	rows := []kc.Product{values("a", "list", first), values("b", "list", second), values("c", "list", first), values("d", "list", second), values("e", "another", first)}
	judge := &pairJudge{}
	result, err := deduplicate(t.Context(), rows, func() (kc.Deps, error) {
		return kc.Deps{Chat: judge, Embed: merger{}, LLMMaxLength: 4096, LLMMaxOutput: 2048}, nil
	}, "chat")
	if err != nil || len(result) != 3 || judge.calls != 1 {
		t.Fatal("batch shape", err, len(result), judge.calls)
	}
	for i, name := range []string{"North", "South", "e"} {
		got := result[i]
		ids := [][]string{{"a", "c"}, {"b", "d"}, {"e"}}[i]
		if text(got.Meta, "name") != name || !slices.Equal(list(got.Meta["source_doc_ids"]), ids) {
			t.Fatal("wrong ownership", name, got.Meta)
		}
		chunks := list(got.Meta["source_chunk_ids"])
		if len(chunks) != len(ids) {
			t.Fatal("lost source chunks")
		}
		for i, id := range ids {
			if chunks[i] != "chunk-"+id {
				t.Fatal("wrong chunk provenance")
			}
		}
	}
	for _, p := range rows {
		if len(list(p.Meta["source_chunk_ids"])) != 1 {
			t.Fatal("original inputs modified")
		}
	}
}
