package knowledgecompiler

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"unicode/utf8"

	"gorm.io/gorm"

	base "multirag/internal/common"
	"multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/tokenizer"
)

func TestCompilerSelectsDeclaredPayloadAndKeepsPositions(t *testing.T) {
	source := strings.Repeat("中文段落用于测试中英文分句标点与多行正文的保留。", 17) + "\r\n\r\n" + strings.Repeat("🙂abcdef", 513)
	for _, kind := range []string{"json", "chunks", "text", "markdown", "html"} {
		var data any = source
		if kind == "json" || kind == "chunks" {
			data = []map[string]any{{"content_with_weight": source, "img_id": ""}}
		}
		in := map[string]any{"output_format": kind, kind: data, "ids": []any{"not input"}}
		intact, err := compilerRows(in, false)
		if err != nil || len(intact) != 1 || intact[0].(map[string]any)["text"] != source {
			t.Fatalf("%s intact %v", kind, err)
		}
		parts, err := compilerRows(in, true)
		if err != nil || len(parts) < 3 {
			t.Fatalf("%s split %d %v", kind, len(parts), err)
		}
		var joined strings.Builder
		for _, part := range parts {
			text := part.(map[string]any)["text"].(string)
			if !utf8.ValidString(text) || tokenizer.NumTokensFromString(text) > candidateTokens {
				t.Fatalf("invalid split for %s", kind)
			}
			joined.WriteString(text)
		}
		if joined.String() != source {
			t.Fatalf("source not preserved for %s", kind)
		}
	}
	for _, invalid := range []map[string]any{{"output_format": "unknown"}, {"chunks": "not a list"}, {"chunks": []any{"not a record"}}, {"output_format": "json", "json": []any{map[string]any{"text": 3}}}, {"output_format": "html", "html": true}} {
		if _, err := compilerRows(invalid, true); err == nil {
			t.Fatalf("bad payload accepted: %v", invalid)
		}
	}
	if rows, err := compilerRows(map[string]any{"metadata": []any{"a"}}, true); err != nil || len(rows) != 0 {
		t.Fatal(rows, err)
	}
	table := "| A | B |\n| --- | :---: |\n" + strings.Repeat("| a | b |\n", 150)
	code := "~~~go\n" + strings.Repeat("println(1)\n", 100) + "~~~~\n"
	tail := "~~~\n" + strings.Repeat("unclosed\n", 100)
	rows, err := compilerRows(map[string]any{"output_format": "markdown", "markdown": "Intro\n" + table + code + tail}, true)
	if err != nil || len(rows) != 4 {
		t.Fatal(len(rows), err)
	}
	for i, want := range []string{"Intro\n", table, code, tail} {
		if rows[i].(map[string]any)["text"] != want {
			t.Fatalf("split atomic row %d", i)
		}
	}
	if rows[1].(map[string]any)["doc_type_kwd"] != "table" {
		t.Fatal(rows[1])
	}
	raw := []map[string]any{{"bbox": []int{1, 2}, "text": source}, {"layout_type": "figure", "text": source}, {"img_id": "image"}, {"text": "<table>" + source + "</table>"}, {"positions": []int{1}, "text": source}, {"text": table}, {"text": code}}
	atomic, err := compilerRows(map[string]any{"json": raw, "output_format": "json"}, true)
	if err != nil || len(atomic) != len(raw) {
		t.Fatal(len(atomic), err)
	}
	for i, row := range raw {
		if !reflect.DeepEqual(atomic[i], row) {
			t.Fatal(i)
		}
	}
}

func TestCompilerInvalidSemanticSwitchNeverTriggersAModel(t *testing.T) {
	for _, cfg := range []map[string]any{{"rechunk": 1}, {"rechunk": "true"}, {"rechunk": nil}, {"rechunk_rules": false}, {"rechunk_rules": nil}, {"kind": "wiki", "rechunk": true}, {"kind": "tree", "rechunk": true}, {"kind": "empty", "rechunk": true}, {"kind": "session_graph", "rechunk": true}} {
		if _, err := groupingTemplate([]common.Template{{ParserConfig: cfg, Variant: common.VariantStructure}}); err == nil {
			t.Fatalf("accepted %v", cfg)
		}
	}
	if first, err := groupingTemplate([]common.Template{{ParserConfig: map[string]any{"raptor": map[string]any{"rechunk": true}}, Variant: common.VariantTree}}); err != nil || first != -1 {
		t.Fatal(first, err)
	}
}

type groupedChat struct {
	mu    sync.Mutex
	calls []string
	fail  bool
}

func (m *groupedChat) Chat(ctx context.Context, req common.ChatRequest) (*common.ChatResponse, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	response := func(text string) (*common.ChatResponse, error) { return &common.ChatResponse{Content: text}, nil }
	if strings.Contains(req.SystemPrompt, "## Semantic grouping:") {
		m.calls = append(m.calls, "group")
		if m.fail {
			return response("invalid response")
		}
		if !strings.Contains(req.SystemPrompt, "Use boundaries") || !strings.Contains(req.UserPrompt, "[CHUNK_ID: t1]") || strings.Contains(req.UserPrompt, "hidden") {
			return nil, errors.New("incorrect grouping prompt")
		}
		return response("{\"chunks\":[{\"id\":\"c1\",\"source_chunk_ids\":[\"t2-t1\"],\"text\":\"fabricated\"}],\"items\":[{\"name\":\"Mars\",\"source_chunk_ids\":[\"c1\",\"t2\",\"unknown\"]}]}")
	}
	if !req.JSONMode {
		m.calls = append(m.calls, "outline")
		return proseChat{}.Chat(ctx, req)
	}
	id := base.ChunkID("doc", "First\n\nSecond")
	if !strings.Contains(req.UserPrompt, "[CHUNK_ID: "+id+"]") || strings.Contains(req.UserPrompt, "fabricated") || strings.Contains(req.UserPrompt, "[CHUNK_ID: t1]") {
		return nil, errors.New("prompt contains temporary addresses")
	}
	if strings.Contains(req.SystemPrompt, "## Known Entities:") {
		m.calls = append(m.calls, "edges")
		return response(fmt.Sprintf("{\"items\":[{\"source\":\"Mars\",\"target\":\"Mars\",\"type\":\"near\",\"source_chunk_ids\":[\"%s\",\"c1\",\"t2\"]}]}", id))
	}
	m.calls = append(m.calls, "plain")
	return response(fmt.Sprintf("{\"items\":[{\"name\":\"Planet\",\"source_chunk_ids\":[\"%s\"]}]}", id))
}

func TestCompilerUsesSemanticBoundariesAcrossTemplatesAndRecordsInOrder(t *testing.T) {
	for _, variant := range []common.Variant{common.VariantStructure, common.VariantMindmap} {
		t.Run(string(variant), func(t *testing.T) {
			chat := &groupedChat{}
			first := graphParserConfig()
			first["kind"], first["rechunk"], first["rechunk_rules"] = "knowledge_graph", true, "Use boundaries"
			if variant == common.VariantMindmap {
				first["kind"] = "mind_map"
			}
			second := map[string]any{"kind": "knowledge_graph", "rechunk": true, "rechunk_rules": "Never run this grouping"}
			templates := []common.Template{{ID: "before", Kind: "knowledge_graph", Variant: common.VariantStructure, ParserConfig: map[string]any{"kind": "knowledge_graph"}}, {ID: "selected", Kind: first["kind"].(string), Variant: variant, ParserConfig: first}, {ID: "after", Kind: "knowledge_graph", Variant: common.VariantStructure, ParserConfig: second}}
			common.SetTemplateResolver(func(ctx context.Context, db *gorm.DB, tenant string, selector common.Selector) ([]common.Template, error) {
				if tenant != "owner" || selector.GroupID != "g" {
					return nil, errors.New("untrusted identity")
				}
				return templates, nil
			})
			common.SetDepsResolver(func(ctx context.Context, db *gorm.DB, tenant, model, embed string) (common.Deps, error) {
				if tenant != "owner" || model != "model" || embed != "embed" {
					return common.Deps{}, errors.New("wrong model")
				}
				return common.Deps{Chat: chat, Embed: mockEmbedder{dim: 8}, LLMMaxLength: 8192}, nil
			})
			t.Cleanup(func() { common.SetTemplateResolver(nil); common.SetDepsResolver(nil) })
			c, err := NewKnowledgeCompilerComponent("Compiler", map[string]any{"compilation_template_group_id": "g"})
			if err != nil {
				t.Fatal(err)
			}
			var records []map[string]any
			scope := common.Scope{TenantID: "owner", DatasetID: "kb", DocID: "doc", LLMID: "model", EmbeddingModel: "embed", Record: func(row map[string]any) error { records = append(records, row); return nil }}
			ctx := common.WithScope(t.Context(), scope)
			raw := []map[string]any{{"text": "First", "q_2_vec": []float32{1, 0}, "summary": "old", "id": "untrusted", "content_ltks": "stale"}, {"text": "Second"}, {"text": "hidden", "available_int": 0}}
			input := map[string]any{"chunks": raw, "tenant_id": "foreign", "llm_id": "other"}
			before, _ := json.Marshal(input)
			out, err := c.Invoke(ctx, &gorm.DB{}, input)
			if err != nil {
				t.Fatal(err)
			}
			id := base.ChunkID("doc", "First\n\nSecond")
			after, _ := json.Marshal(input)
			if string(before) != string(after) || second["rechunk"] != true {
				t.Fatal("mutated caller state")
			}
			rows := out["chunks"].([]any)
			if len(rows) != len(records)+2 || len(records) < 5 {
				t.Fatalf("wrong source or product count %d/%d", len(rows), len(records))
			}
			group := rows[0].(map[string]any)
			if group["text"] != "First\n\nSecond" || group["id"] != id || group["q_2_vec"] != nil || group["summary"] != nil || group["content_ltks"] != nil || rows[1].(map[string]any)["text"] != "hidden" {
				t.Fatal(group)
			}
			var keys []string
			for _, row := range records {
				if !slices.Equal(metaStringSlice(row, "source_chunk_ids"), []string{id}) {
					t.Fatalf("invalid reference in %#v", row)
				}
				keys = append(keys, metaStringSlice(row, "compilation_template_ids")[0])
			}
			if !slices.Equal(slices.Compact(keys), []string{"before", "selected", "after"}) {
				t.Fatal(keys)
			}
			secondCall := "edges"
			if variant == common.VariantMindmap {
				secondCall = "outline"
			}
			if !slices.Equal(chat.calls, []string{"group", secondCall, "plain", "plain"}) {
				t.Fatal(chat.calls)
			}
			records = nil
			chat.fail = true
			if _, err := c.Invoke(ctx, &gorm.DB{}, input); err == nil || len(records) != 0 {
				t.Fatal("bad provider response published")
			}
		})
	}
}
