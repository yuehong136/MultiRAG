package component

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/entity/models"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/utility"
)

func TestMistralPDFPageFilterAndLayout(t *testing.T) {
	old := pdfVisionPageRenderer
	t.Cleanup(func() { pdfVisionPageRenderer = old })
	pdfVisionPageRenderer = func(ctx context.Context, _ []byte, pages [][]int, visit func(pdfVisionPage) error) error {
		indices, err := utility.PDFPageIndexes(pages, 0, 3)
		if err != nil {
			return err
		}
		for _, idx := range indices {
			if err := visit(pdfVisionPage{PageNumber: idx + 1, WidthPts: 120, HeightPts: 80}); err != nil {
				return err
			}
		}
		return nil
	}
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var payload struct {
			Pages []int
			Model string
		}
		if json.NewDecoder(r.Body).Decode(&payload) != nil || fmt.Sprint(payload.Pages) != "[0 1 3]" || payload.Model != "selected" || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("wrong Mistral binding or page selection")
		}
		fmt.Fprint(w, `{"pages":[{"index":0,"markdown":"First"},{"index":1,"blocks":[{"type":"table","content":"<table/>"}]},{"index":3,"dimensions":{"width":240,"height":160},"blocks":[{"type":"header","content":"hidden"},{"type":"image"},{"type":"image","top_left_x":180,"top_left_y":100,"bottom_right_x":-4,"bottom_right_y":20}]}]}`)
	}))
	defer server.Close()
	model := models.NewMistralOCRModel(map[string]string{"default": server.URL}, models.URLSuffix{OCR: "ocr", Models: "models"})
	ctx := WithMistralOCRResolver(t.Context(), func(ctx context.Context, _ *gorm.DB, tenant, ref string) (*models.MistralOCRModel, string, *models.APIConfig, error) {
		if tenant != "owner" || ref != "chosen@instance@Mistral OCR" {
			t.Fatalf("selection %s/%s", tenant, ref)
		}
		return model, "selected", &models.APIConfig{APIKey: new("fixture")}, nil
	})
	setup := schema.ParserSetup{"pages": [][]int{{4, 4}, {1, 2}}}
	out, err := dispatchMistralPDF(ctx, nil, "x.pdf", []byte("%PDF-fixture"), "owner", "chosen@instance@Mistral OCR", setup)
	if err != nil || len(out.JSON) != 3 || out.JSON[0]["text"] != "First" || out.JSON[1]["doc_type_kwd"] != "table" || out.JSON[2]["text"] != "image 1" || fmt.Sprint(out.JSON[2]["_pdf_positions"]) != "[[4 0 90 10 50]]" {
		t.Fatalf("layout %+v %v", out.JSON, err)
	}
	setup["pages"] = [][]int{{8, 9}}
	if _, err := dispatchMistralPDF(ctx, nil, "x.pdf", []byte("%PDF-fixture"), "owner", "chosen@instance@Mistral OCR", setup); err == nil || calls.Load() != 1 {
		t.Fatal("empty selection dispatched")
	}
}
