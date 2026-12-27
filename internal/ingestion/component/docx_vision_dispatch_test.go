package component

import (
	"context"
	"errors"
	"strings"
	"sync/atomic"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/utility"
)

type docxTestModel struct {
	models.ModelDriver
	calls  atomic.Int32
	cancel context.CancelFunc
}

func (m *docxTestModel) ChatWithMessages(ctx context.Context, name string, msgs []models.Message, api *models.APIConfig, cfg *models.ChatConfig, usage *common.ModelUsage) (*models.ChatResponse, error) {
	m.calls.Add(1)
	if api.Context == nil || cfg.Vision == nil || !*cfg.Vision || name != "vision" || len(msgs) != 1 {
		return nil, errors.New("unexpected vision binding")
	}
	parts := msgs[0].Content.([]any)
	uri := parts[1].(map[string]any)["image_url"].(map[string]any)["url"].(string)
	var answer string
	switch {
	case strings.HasSuffix(uri, ",b25l"):
		if !strings.Contains(parts[0].(map[string]any)["text"].(string), "Before") {
			return nil, errors.New("missing context")
		}
		answer = "  First  "
	case strings.HasSuffix(uri, ",dHdv"):
		answer = "Second"
	default:
		return nil, errors.New("model error")
	}
	if m.cancel != nil {
		m.cancel()
	}
	return &models.ChatResponse{Answer: &answer}, nil
}
func bindDOCXTestModel(t *testing.T, driver *docxTestModel) context.Context {
	t.Helper()
	shared := &models.APIConfig{}
	t.Cleanup(func() {
		if shared.Context != nil {
			t.Error("mutated tenant configuration")
		}
	})
	return WithMediaModelResolver(t.Context(), "tenant", func(_ context.Context, _ *gorm.DB, tenant string, kind entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
		if tenant != "tenant" || kind != entity.ModelTypeImage2Text {
			t.Fatalf("unexpected tenant or type: %s %s", tenant, kind)
		}
		return driver, "vision", shared, nil
	})
}

func TestDOCXVisionKeepsSectionIdentity(t *testing.T) {
	driver := &docxTestModel{}
	ctx := bindDOCXTestModel(t, driver)
	result := parserDispatchResult{OutputFormat: "json", JSON: []map[string]any{
		{"doc_type_kwd": "text", "text": "Before", "image": "b25l"},
		{"doc_type_kwd": "image", "text": "", "image": "b25l", "context_above": "Before"},
		{"doc_type_kwd": "table", "text": "<table/>", "image": "dHdv"},
		{"doc_type_kwd": "image", "text": "caption", "image": "error"},
		{"doc_type_kwd": "image", "text": "blank", "image": " "},
	}}
	if _, handled, err := maybeDispatchDOCXVision(ctx, nil, utility.FileTypeDOCX, result, map[string]any{"tenant_id": "other"}); handled || err != nil || driver.calls.Load() != 0 {
		t.Fatal("foreign tenant reached model")
	}
	got, handled, err := maybeDispatchDOCXVision(ctx, nil, utility.FileTypeDOCX, result, nil)
	if err != nil || !handled || driver.calls.Load() != 3 {
		t.Fatalf("vision %v, %v, calls %d", handled, err, driver.calls.Load())
	}
	for i, want := range []string{"Before", "First", "<table/>\nSecond", "caption", "blank"} {
		if got.JSON[i]["text"] != want {
			t.Errorf("section %d: %v", i, got.JSON[i])
		}
	}
	md := parserDispatchResult{OutputFormat: "markdown", Markdown: "Before after", File: map[string]any{
		"figures": []map[string]any{{"image": "b25l", "marker": "Before", "context_above": "Before"}, {"image": "dHdv", "marker": "Before"}},
	}}
	got, handled, err = maybeDispatchDOCXVision(ctx, nil, utility.FileTypeDOCX, md, nil)
	if err != nil || !handled || got.Markdown != "Before\n\nFirst\n\nSecond after" {
		t.Errorf("markdown: %q %v", got.Markdown, err)
	}
}

func TestDOCXVisionCancellationLeavesSectionsIntact(t *testing.T) {
	driver := &docxTestModel{}
	ctx, cancel := context.WithCancel(bindDOCXTestModel(t, driver))
	defer cancel()
	driver.cancel = cancel
	result := parserDispatchResult{OutputFormat: "json", JSON: []map[string]any{{"text": "caption", "doc_type_kwd": "image", "image": "dHdv"}}}
	got, handled, err := maybeDispatchDOCXVision(ctx, nil, utility.FileTypeDOCX, result, nil)
	if handled || !errors.Is(err, context.Canceled) || got.JSON[0]["text"] != "caption" || driver.calls.Load() != 1 {
		t.Fatalf("cancelled: %+v %v", got, err)
	}
}

func TestMarkdownVisionDescribesOnlyImageBackedTables(t *testing.T) {
	driver := &docxTestModel{}
	ctx := bindDOCXTestModel(t, driver)
	result := parserDispatchResult{OutputFormat: "json", JSON: []map[string]any{{"doc_type_kwd": "table", "text": "<table/>", "image": "dHdv"}, {"doc_type_kwd": "table", "text": "plain"}, {"doc_type_kwd": "text", "text": "raw", "image": "b25l"}}}
	got, handled, err := maybeDispatchMarkdownVision(ctx, nil, utility.FileTypeMarkdown, result, nil)
	if err != nil || !handled || driver.calls.Load() != 1 || got.JSON[0]["text"] != "<table/>\n\nSecond" || got.JSON[1]["text"] != "plain" || got.JSON[2]["text"] != "raw" {
		t.Fatalf("tables: %v %+v", err, got.JSON)
	}
}
