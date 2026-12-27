package task

import (
	"context"
	"errors"
	"strings"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/entity/models"

	"multirag/internal/common"
)

// stubDriver records the texts passed to Embed for verification.
type stubDriver struct {
	models.ModelDriver
	capturedTexts []string
}

func (d *stubDriver) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *models.APIConfig, embeddingConfig *models.EmbeddingConfig, _ *common.ModelUsage) ([]models.EmbeddingData, error) {
	d.capturedTexts = texts
	result := make([]models.EmbeddingData, len(texts))
	for i := range texts {
		result[i] = models.EmbeddingData{
			Embedding:  []float64{float64(i), 0.1},
			Index:      i,
			TokenCount: len(texts[i]),
		}
	}
	return result, nil
}
func makeTestEmbeddingModel(stub *stubDriver, maxTokens int) *models.EmbeddingModel {
	return &models.EmbeddingModel{
		ModelDriver: stub,
		ModelName:   strPtr("test-model"),
		APIConfig:   &models.APIConfig{},
		MaxTokens:   maxTokens,
	}
}

// =============================================================================
// encodeTexts — must truncate texts before passing to ModelDriver.Embed
// Python: truncated = truncate_texts(txts, model.max_length); model.encode(truncated)
// =============================================================================

func TestEncodeTexts_TruncatesBeforeEmbed(t *testing.T) {
	stub := &stubDriver{}
	model := makeTestEmbeddingModel(stub, 12)
	// "hello world" is 2 tokens, safeMax = 12-10 = 2, fits
	texts := []string{"hello world"}
	_, _, err := encodeTexts(t.Context(), model, texts)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(stub.capturedTexts) != 1 {
		t.Fatalf("captured %d texts, want 1", len(stub.capturedTexts))
	}
	if stub.capturedTexts[0] != "hello world" {
		t.Errorf("texts should pass through when within limit, got %q", stub.capturedTexts[0])
	}
}

func TestEncodeTexts_TruncatesLongText(t *testing.T) {
	stub := &stubDriver{}
	model := makeTestEmbeddingModel(stub, 12)
	// safeMax = 12-10 = 2 tokens. Text > 2 tokens should be truncated.
	longText := strings.Repeat("hello world ", 20) // 40 tokens
	texts := []string{longText}
	_, _, err := encodeTexts(t.Context(), model, texts)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(stub.capturedTexts) != 1 {
		t.Fatalf("captured %d texts, want 1", len(stub.capturedTexts))
	}
	// The text passed to Embed must be SHORTER than the original
	if len(stub.capturedTexts[0]) >= len(longText) {
		t.Errorf("text should be truncated before embed: original=%d, truncated=%d",
			len(longText), len(stub.capturedTexts[0]))
	}
}

func TestEncodeTexts_TokenCountSum(t *testing.T) {
	stub := &stubDriver{}
	model := makeTestEmbeddingModel(stub, 100)
	texts := []string{"hello", "world"}
	_, totalTokens, err := encodeTexts(t.Context(), model, texts)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if totalTokens <= 0 {
		t.Errorf("expected positive token count, got %d", totalTokens)
	}
}

func TestEncodeTexts_ReturnsVectors(t *testing.T) {
	stub := &stubDriver{}
	model := makeTestEmbeddingModel(stub, 100)
	texts := []string{"a", "b", "c"}
	vecs, _, err := encodeTexts(t.Context(), model, texts)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(vecs) != 3 {
		t.Fatalf("expected 3 vectors, got %d", len(vecs))
	}
}

// =============================================================================
// GetEmbeddingDimension
// =============================================================================

func TestTestEncodeForDim_ReturnsDimension(t *testing.T) {
	stub := &stubDriver{}
	model := makeTestEmbeddingModel(stub, 100)
	dim, err := getEmbeddingDimension(t.Context(), model)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dim != 2 {
		t.Errorf("dim = %d, want 2 (stubDriver returns 2-element vectors)", dim)
	}
}

func TestTestEncodeForDim_ModelError(t *testing.T) {
	stub := &stubDriver{}
	model := makeTestEmbeddingModel(stub, 100)
	model.ModelDriver = &errDriver{}
	_, err := getEmbeddingDimension(t.Context(), model)
	if err == nil {
		t.Error("expected error from failing driver")
	}
}

type errDriver struct{ models.ModelDriver }

func (d *errDriver) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *models.APIConfig, embeddingConfig *models.EmbeddingConfig, _ *common.ModelUsage) ([]models.EmbeddingData, error) {
	return nil, errors.New("embed error")
}

func TestEmbedderResolverRequiresBoundDataset(t *testing.T) {
	calls := 0
	offline := errors.New("dataset encoder offline")
	resolve := newEmbedderResolver(func(_ context.Context, _ *gorm.DB, kb *entity.Knowledgebase) (*models.EmbeddingModel, error) {
		calls++
		if kb.ID != "dataset" || kb.TenantID != "tenant" {
			t.Fatal("unexpected dataset")
		}
		return nil, offline
	})
	for _, kb := range []*entity.Knowledgebase{nil, {ID: "dataset"}, {TenantID: "tenant"}} {
		if enc, err := resolve(t.Context(), nil, kb); err == nil || enc != nil {
			t.Fatalf("accepted incomplete scope: %v", kb)
		}
	}
	kb := &entity.Knowledgebase{ID: "dataset", TenantID: "tenant", EmbdID: "  "}
	if enc, err := resolve(t.Context(), nil, kb); err != nil || enc != nil || calls != 0 {
		t.Fatalf("unbound dataset: %v %v calls=%d", enc, err, calls)
	}
	id := "12345678901234567890123456789012"
	for i, binding := range []*entity.Knowledgebase{
		{ID: kb.ID, TenantID: kb.TenantID, EmbdID: "dataset@provider"},
		{ID: kb.ID, TenantID: kb.TenantID, TenantEmbdID: &id},
	} {
		if enc, err := resolve(t.Context(), nil, binding); !errors.Is(err, offline) || enc != nil || calls != i+1 {
			t.Fatalf("binding %d: %v %v calls=%d", i, enc, err, calls)
		}
	}
}
