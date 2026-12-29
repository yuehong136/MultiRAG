package knowledgecompiler

import (
	"context"
	"fmt"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
	"multirag/internal/ingestion/component/knowledge_compiler/common"
)

type compilerWikiCalls struct{ maps, plans, drafts int }

func (c *compilerWikiCalls) Chat(ctx context.Context, req common.ChatRequest) (*common.ChatResponse, error) {
	if !req.JSONMode {
		c.drafts++
		return &common.ChatResponse{Content: "A reviewed article."}, nil
	}
	if strings.Contains(req.UserPrompt, "Extract all knowledge") {
		c.maps++
		return (proseChat{}).Chat(ctx, req)
	}
	if strings.Contains(req.UserPrompt, "Return a JSON compilation plan") {
		c.plans++
		return &common.ChatResponse{Content: `{"pages":[{"title":"Index","entity_names":["Corpus"],"page_type":"topic"}]}`}, nil
	}
	return nil, fmt.Errorf("unexpected model call")
}

// Both registry entries consume a saved template. The real document node
// validates its selection, while only the KB job may publish aggregate rows.
func TestRegisteredWikiModes(t *testing.T) {
	defer common.SetTemplateResolver(nil)
	defer common.SetDepsResolver(nil)
	for _, node := range []string{"Compiler", "KnowledgeCompiler"} {
		factory, _, _, ok := runtime.DefaultRegistry.Lookup(node)
		if !ok {
			t.Fatal(node)
		}
		for _, mode := range []any{nil, "ENTITY", " topic ", false, "unknown"} {
			t.Run(fmt.Sprint(node, "-", mode), func(t *testing.T) {
				calls := &compilerWikiCalls{}
				common.SetTemplateResolver(func(_ context.Context, _ *gorm.DB, tenant string, s common.Selector) ([]common.Template, error) {
					if s.GroupID != "group" || tenant != "tenant" {
						t.Fatal("wrong selector or tenant")
					}
					return []common.Template{{ID: "page", Kind: "wiki", Variant: common.VariantWiki, ParserConfig: map[string]any{"mode": mode}}}, nil
				})
				common.SetDepsResolver(func(_ context.Context, _ *gorm.DB, tenant, chat, embed string) (common.Deps, error) {
					if chat != "chat" || embed != "embed" || tenant != "tenant" {
						t.Fatal("wrong model binding")
					}
					return common.Deps{Chat: calls, Embed: mockEmbedder{dim: 8}}, nil
				})
				instance, err := factory(node, map[string]any{"compilation_template_group_id": "group"})
				if err != nil {
					t.Fatal(err)
				}
				ctx := common.WithScope(t.Context(), common.Scope{TenantID: "tenant", DatasetID: "dataset", DocID: "doc", LLMID: "chat", EmbeddingModel: "embed"})
				rows, err := instance.Invoke(ctx, &gorm.DB{}, map[string]any{
					"chunks":        []any{map[string]any{"id": "untrusted", "text": "Corpus"}},
					"parser_config": map[string]any{"mode": "topic"},
				})
				if mode == false || mode == "unknown" {
					if err == nil || *calls != (compilerWikiCalls{}) {
						t.Fatal("accepted an invalid saved Wiki mode")
					}
					return
				}
				if err != nil {
					t.Fatal(err)
				}
				if node == "Compiler" {
					if *calls != (compilerWikiCalls{}) || len(rows["chunks"].([]any)) != 1 {
						t.Fatal("document node ran the dataset compiler")
					}
					return
				}
				want := compilerWikiCalls{maps: 1, drafts: 1}
				kind := "concept"
				if mode == " topic " {
					want.plans = 1
					kind = "topic"
				}
				chunks := rows["chunks"].([]any)
				if *calls != want || len(chunks) != 2 {
					t.Fatalf("unexpected article count/calls %d/%+v", len(chunks), calls)
				}
				page := chunks[1].(map[string]any)
				if page["kc_page_type"] != kind || page["kc_kind"] != "page" || page["compile_kwd"] != "wiki_page" || len(metaStringSlice(page, "source_chunk_ids")) != 1 {
					t.Fatalf("article mismatch %v", page)
				}
			})
		}
	}
}
