//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.

package pipeline

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/agent/templates"
	"multirag/internal/agent/runtime"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/ingestion/component/schema"
)

type compilerModel struct{}

func (compilerModel) Chat(ctx context.Context, req kc.ChatRequest) (*kc.ChatResponse, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	prompt := req.UserPrompt
	if !req.JSONMode {
		prompt = req.SystemPrompt
	}
	if req.LLMID == "" || !strings.Contains(prompt, "Mars") {
		return nil, fmt.Errorf("missing bound model or source")
	}
	if !req.JSONMode {
		return &kc.ChatResponse{Content: "# Planets\n- Mars"}, nil
	}
	return &kc.ChatResponse{Content: `{"items":[{"name":"Mars","type":"planet"}]}`}, nil
}
func (compilerModel) Dimensions() int { return 3 }
func (compilerModel) Encode(ctx context.Context, texts []string) ([][]float32, error) {
	out := make([][]float32, len(texts))
	for i := range texts {
		out[i] = []float32{1, 2, 3}
	}
	return out, ctx.Err()
}

func TestKnowledgeCompilerTemplate(t *testing.T) {
	for _, name := range []string{"File", "Parser", "TokenChunker", "KnowledgeCompiler", "Compiler"} {
		if _, _, _, ok := runtime.DefaultRegistry.Lookup(name); !ok {
			t.Fatalf("unregistered %s", name)
		}
	}
	var template map[string]any
	if err := json.Unmarshal(templates.Compiler, &template); err != nil {
		t.Fatal(err)
	}
	if template["title"].(map[string]any)["en"] != "Knowledge Compiler" {
		t.Fatal("unexpected example title")
	}
	t.Run("builtin", func(t *testing.T) { runCompilerTemplate(t, templates.Compiler, false) })
	// Replace the built-in with a saved group and inherit the node model.
	graph := template["dsl"].(map[string]any)
	components := graph["components"].(map[string]any)
	compiler := components["Compiler:KnownSwiftLions"].(map[string]any)
	delete(components, "Compiler:KnownSwiftLions")
	components["Compiler:Saved"] = compiler
	compiler["obj"] = map[string]any{"component_name": "Compiler", "params": map[string]any{"llm_id": strings.Repeat("a", 32), "compilation_template_group_id": "alpha"}}
	components["TokenChunker:SixApplesFall"].(map[string]any)["downstream"] = []string{"Compiler:Saved"}
	delete(graph, "graph")
	raw, err := json.Marshal(template)
	if err != nil {
		t.Fatal(err)
	}
	t.Run("saved", func(t *testing.T) { runCompilerTemplate(t, raw, true) })
}

func runCompilerTemplate(t *testing.T, raw []byte, grouped bool) {
	t.Helper()
	requireTokenizerPool(t)
	original := runtime.DefaultFactory()
	runtime.InstallDefaultRegistryFactory()
	t.Cleanup(func() { runtime.SetDefaultFactory(original) })
	mem := withRealTemplateDeps(t)
	doc := seedTemplateDocument(t, mem, "compiler.txt", "test-bucket", "fixtures/compiler.txt", "Mars is a planet.")
	pipe, err := NewPipelineFromDSL(raw, "compiler-real")
	if err != nil {
		t.Fatal(err)
	}
	var models []string
	kc.SetDepsResolver(func(ctx context.Context, db *gorm.DB, tenant, model, embed string) (kc.Deps, error) {
		if tenant != "tenant" || embed != "embedding" {
			return kc.Deps{}, errors.New("changed scope")
		}
		models = append(models, model)
		return kc.Deps{Chat: compilerModel{}, Embed: compilerModel{}}, nil
	})
	kc.SetTemplateResolver(func(ctx context.Context, db *gorm.DB, tenant string, selector kc.Selector) ([]kc.Template, error) {
		if tenant != "tenant" || selector != (kc.Selector{GroupID: "alpha"}) {
			return nil, errors.New("invalid group request")
		}
		return []kc.Template{
			{ID: "first", Kind: "list", Variant: kc.VariantStructure, ParserConfig: map[string]any{"kind": "list", "llm_id": "special"}},
			{ID: "second", Kind: "mind_map", Variant: kc.VariantMindmap},
		}, nil
	})
	t.Cleanup(func() { kc.SetDepsResolver(nil); kc.SetTemplateResolver(nil) })
	var recorded []string
	ctx := kc.WithScope(t.Context(), kc.Scope{TenantID: "tenant", DocID: doc, DatasetID: "kb", EmbeddingModel: "embedding", LLMID: "fallback", Record: func(product map[string]any) error {
		if product["doc_id"] != doc || product["scope_kwd"] != "doc" {
			return errors.New("wrong document")
		}
		recorded = append(recorded, product["id"].(string))
		return nil
	}})
	result, err := pipe.Run(ctx, map[string]any{"doc_id": doc}, nil)
	if err != nil {
		t.Fatal(err)
	}
	ids := terminalComponentIDsFromTemplate(t, raw)
	if len(ids) != 1 {
		t.Fatalf("invalid terminal %v", ids)
	}
	payload := terminalPayloadFromRunOutput(t, result, ids[0])
	chunks, ok, err := schema.ChunkDocsFromAny(payload["chunks"])
	if err != nil || !ok || len(recorded) == 0 || len(chunks) != 1+len(recorded) || !strings.Contains(chunks[0].Text, "Mars") {
		t.Fatalf("missing chunks: %d records: %d err: %v", len(chunks), len(recorded), err)
	}
	if grouped {
		if !slices.Equal(models, []string{"special", strings.Repeat("a", 32)}) {
			t.Fatal(models)
		}
	} else if !slices.Equal(models, []string{"fallback"}) {
		t.Fatal(models)
	}
	for i, doc := range chunks[1:] {
		row := doc.ToMap()
		if row["id"] != recorded[i] || row["content_with_weight"] == nil || row["compile_kwd"] == nil || row["q_3_vec"] == nil || grouped && row["compilation_template_ids"] == nil {
			t.Fatalf("lost compiled row: %v", row)
		}
	}
}
