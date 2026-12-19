package service_test

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"slices"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/handler"
	"multirag/internal/service"
)

func TestPaddleOCRGlobalAndProviderCatalogs(t *testing.T) {
	root := filepath.Join("..", "..", "configs")
	catalog, err := models.NewProviderManager(filepath.Join(root, "models"))
	if err != nil {
		t.Fatal(err)
	}
	if err := catalog.LoadAllModels(filepath.Join(root, "all_models.json")); err != nil {
		t.Fatal(err)
	}
	h := handler.NewModelHandler(service.NewModelProviderServiceWithCatalog(catalog, nil))
	api := gin.New()
	api.GET("/api/v1/all-models/*model_name", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "catalog-reader"})
		h.ShowModel(c)
	})

	for _, tc := range []struct {
		lookup, canonical string
		types             []string
		cloud, local      bool
	}{
		{"paddleocr-vl-1.5", "", nil, true, false},
		{"paddleocr/pp-ocrv5", "paddleocr/pp-ocrv5", []string{"ocr"}, false, false},
		{"PP-OCRv5", "paddleocr/pp-ocrv5", []string{"ocr"}, true, false},
		{"PP-StructureV3", "paddleocr/pp-structurev3", []string{"ocr"}, true, false},
		{"PPStructureV3", "", nil, false, false},
		{"PP-ChatOCRv4", "PP-ChatOCRv4", []string{"ocr"}, false, false},
		{"PPChatOCRv4Doc", "PP-ChatOCRv4", []string{"ocr"}, false, false},
		{"PaddleOCR-VL", "paddlepaddle/paddleocr-vl", []string{"chat", "vision", "image2text", "ocr"}, true, true},
	} {
		t.Run(tc.lookup, func(t *testing.T) {
			rec := httptest.NewRecorder()
			api.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/v1/all-models/"+base64.StdEncoding.EncodeToString([]byte(tc.lookup)), nil))
			var body struct {
				Code common.ErrorCode `json:"code"`
				Data *models.Model    `json:"data"`
			}
			if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			if tc.canonical == "" {
				if body.Code != common.CodeNotFound || body.Data != nil {
					t.Fatalf("retired alias returned %s", rec.Body.String())
				}
			} else if rec.Code != http.StatusOK || body.Code != common.CodeSuccess || body.Data == nil || body.Data.Name != tc.canonical || !slices.Equal(body.Data.ModelTypes, tc.types) {
				t.Fatalf("unexpected catalog response: %s", rec.Body.String())
			}
			for provider, want := range map[string]bool{"PaddleOCR": tc.cloud, "PaddleOCR_Local": tc.local} {
				model, err := catalog.GetModelByName(provider, tc.lookup)
				if (err == nil) != want || want && !slices.Equal(model.ModelTypes, []string{"ocr"}) {
					t.Fatalf("%s/%s provider model = %+v, err = %v", provider, tc.lookup, model, err)
				}
			}
		})
	}
}
