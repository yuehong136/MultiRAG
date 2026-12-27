package component

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/entity/models"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/utility"
)

type mistralResolverKey struct{}
type mistralResolver func(context.Context, *gorm.DB, string, string) (*models.MistralOCRModel, string, *models.APIConfig, error)

// WithMistralOCRResolver binds the model outside the serialized parser setup.
func WithMistralOCRResolver(ctx context.Context, fn mistralResolver) context.Context {
	return context.WithValue(ctx, mistralResolverKey{}, fn)
}

func mistralPosition(block models.MistralOCRBlock, dimensions models.MistralOCRDimensions, page pdfVisionPage) [][]float64 {
	if block.TopLeftX == nil || block.TopLeftY == nil || block.BottomRightX == nil || block.BottomRightY == nil || dimensions.Width <= 0 || dimensions.Height <= 0 {
		return nil
	}
	scale := func(n, size, end float64) float64 { return min(end, max(0, n/size*end)) }
	x1, x2 := scale(*block.TopLeftX, dimensions.Width, page.WidthPts), scale(*block.BottomRightX, dimensions.Width, page.WidthPts)
	y1, y2 := scale(*block.TopLeftY, dimensions.Height, page.HeightPts), scale(*block.BottomRightY, dimensions.Height, page.HeightPts)
	if x1 == x2 || y1 == y2 {
		return nil
	}
	return [][]float64{{float64(page.PageNumber), min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)}}
}

func dispatchMistralPDF(ctx context.Context, db *gorm.DB, filename string, binary []byte, tenant, selector string, setup schema.ParserSetup) (parserDispatchResult, error) {
	var empty parserDispatchResult
	ranges, err := utility.NormalizePDFPages(setup["pages"])
	if err != nil {
		return empty, err
	}
	resolve, _ := ctx.Value(mistralResolverKey{}).(mistralResolver)
	if resolve == nil || tenant == "" {
		return empty, errors.New("Mistral OCR requires a tenant model")
	}
	ref := strings.TrimPrefix(selector, "model:")
	if strings.EqualFold(ref, "mistral ocr") {
		ref, _ = setup["mistral_ocr_llm_name"].(string)
	}
	driver, name, api, err := resolve(ctx, db, tenant, ref)
	if err != nil || driver == nil || api == nil {
		return empty, errors.New("Mistral OCR model unavailable")
	}
	keep, err := driver.KeepHeaderFooter(api)
	if err != nil {
		return empty, err
	}
	selected := []int{}
	byPage := map[int]pdfVisionPage{}
	err = pdfVisionPageRenderer(ctx, binary, ranges, func(p pdfVisionPage) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		p.ImageURL = "" // The chunker crops the original PDF lazily from its storage reference.
		byPage[p.PageNumber-1] = p
		selected = append(selected, p.PageNumber-1)
		return nil
	})
	if err != nil {
		return empty, err
	}
	if len(selected) == 0 {
		return empty, errors.New("no pages selected for Mistral OCR")
	}
	if len(ranges) == 0 || (len(ranges) == 1 && ranges[0][0] == 1 && ranges[0][1] >= 100000) {
		selected = nil
	}
	pages, err := driver.ParsePDF(ctx, &name, binary, api, selected)
	if err != nil {
		return empty, err
	}
	if err := ctx.Err(); err != nil {
		return empty, err
	}
	items := []map[string]any{}
	var paragraphs []string
	images := 0
	for _, page := range pages {
		source, ok := byPage[page.Index]
		if !ok {
			return empty, errors.New("invalid Mistral OCR page index")
		}
		blocks := page.Blocks
		if len(blocks) == 0 {
			blocks = []models.MistralOCRBlock{{Type: "text", Content: page.Markdown}}
		}
		for _, block := range blocks {
			positions := mistralPosition(block, page.Dimensions, source)
			kind, layout := "text", "text"
			text := strings.TrimSpace(block.Content)
			switch block.Type {
			case "header", "footer":
				if !keep {
					continue
				}
			case "table":
				kind, layout = "table", "table"
			case "image":
				if len(positions) == 0 {
					continue
				}
				kind, layout = "image", "figure"
				images++
				if text == "" {
					text = fmt.Sprintf("image %d", images)
				}
			case "equation", "code":
				layout = block.Type
			}
			if text == "" {
				continue
			}
			item := map[string]any{"text": text, "doc_type_kwd": kind, "layout_type": layout, "page_number": source.PageNumber}
			if len(positions) > 0 {
				item["positions"] = positions
				item["_pdf_positions"] = positions
			}
			items = append(items, item)
			paragraphs = append(paragraphs, text)
		}
	}
	if len(items) == 0 {
		return empty, errors.New("Mistral OCR returned no content")
	}
	result := parserDispatchResult{OutputFormat: "json", JSON: items, File: map[string]any{"name": filename, "parse_method": selector, "page_count": len(pages), "outline": []map[string]any{}}}
	if setup["output_format"] == "markdown" {
		result.JSON = nil
		result.OutputFormat = "markdown"
		result.Markdown = strings.Join(paragraphs, "\n\n")
	}
	return result, nil
}
