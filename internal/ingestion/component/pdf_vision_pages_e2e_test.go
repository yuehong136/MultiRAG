//go:build cgo && pdf_native

package component

import (
	"context"
	"slices"
	"testing"

	"gorm.io/gorm"
	modelModule "multirag/internal/entity/models"

	"multirag/internal/ingestion/component/schema"
	"multirag/internal/parser/testpdf"
)

func TestSelectedVisionPageCalls(t *testing.T) {
	oldLoader, oldResolver, oldInvoker := pdfVisionPromptLoader, pdfVisionModelResolver, pdfVisionChatInvoker
	t.Cleanup(func() {
		pdfVisionPromptLoader, pdfVisionModelResolver, pdfVisionChatInvoker = oldLoader, oldResolver, oldInvoker
	})
	pdfVisionPromptLoader = func(string) (string, error) { return "Page {{ page }}", nil }
	bindings := 0
	pdfVisionModelResolver = func(_ context.Context, _ *gorm.DB, tenant, model string) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
		if tenant != "tenant" || model != "CustomVLM" {
			t.Fatal(tenant, model)
		}
		bindings++
		return nil, "vision", nil, nil
	}
	var prompts []string
	pdfVisionChatInvoker = func(_ context.Context, _ modelModule.ModelDriver, _ string, messages []modelModule.Message, _ *modelModule.APIConfig) (*modelModule.ChatResponse, error) {
		content := messages[0].Content.([]any)
		prompt := content[0].(map[string]any)["text"].(string)
		prompts = append(prompts, prompt)
		return &modelModule.ChatResponse{Answer: &prompt}, nil
	}
	data := testpdf.Build("First alpha", "Second beta", "Skipped gamma", "Fourth delta", "Skipped omega")
	run := func(pages [][]int) (parserDispatchResult, error) {
		setup := schema.ParserSetup{"parse_method": "CustomVLM", "pages": pages}
		return dispatchPDFVision(t.Context(), nil, "private.pdf", data, "tenant", "CustomVLM", setup)
	}
	result, err := run([][]int{{4, 4}, {2, 2}, {1, 2}})
	if err != nil || !slices.Equal(prompts, []string{"Page 1", "Page 2", "Page 4"}) || len(result.JSON) != 3 {
		t.Fatal(err, prompts)
	}
	for i, page := range []int{1, 2, 4} {
		row := result.JSON[i]
		if row["page_number"] != page || row["positions"].([][]any)[0][0] != page {
			t.Fatal(i, row["page_number"])
		}
	}
	empty, err := run([][]int{{8, 10}})
	if err != nil || len(empty.JSON) != 0 || len(prompts) != 3 {
		t.Fatal(err, prompts)
	}
	if _, err := run([][]int{{4, 3}}); err == nil || len(prompts) != 3 || bindings != 2 {
		t.Fatal(err, prompts, bindings)
	}
}
