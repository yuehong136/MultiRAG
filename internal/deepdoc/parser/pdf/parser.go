package pdf

import (
	"context"
	"errors"
	"fmt"
	"image"
	"log/slog"
	"sync"

	lyt "multirag/internal/deepdoc/parser/pdf/layout"
	tbl "multirag/internal/deepdoc/parser/pdf/table"
	pdf "multirag/internal/deepdoc/parser/pdf/type"
	util "multirag/internal/deepdoc/parser/pdf/util"
)

// Parser is the main PDF text/layout extraction pipeline.
// It corresponds to RAGFlowPdfParser in pdf_parser.py.
// Parser is stateless after construction — safe to reuse across documents.
type Parser struct {
	Config pdf.ParserConfig

	// SampleChars may be set before sharing this parser between callers.
	SampleChars pdf.SampleFunc
}

// A parse owns its analyzer and derived builder, even when the parser is shared.
type parseRun struct {
	*Parser
	analyzer     pdf.DocAnalyzer
	tableBuilder pdf.TableBuilder
}

func NewParser(cfg pdf.ParserConfig) *Parser {
	if cfg.Zoom <= 0 {
		cfg.Zoom = pdf.DefaultParserConfig().Zoom
	}
	cfg.FromPage = max(0, cfg.FromPage)
	return &Parser{Config: cfg}
}

func (p *Parser) withAnalyzer(doc pdf.DocAnalyzer) *parseRun {
	tb := p.Config.TableBuilder
	if tb == nil && doc != nil {
		tb = NewTableBuilderFor(doc)
	}
	return &parseRun{Parser: p, analyzer: doc, tableBuilder: tb}
}

// ── TableBuilder factory ───────────────────────────────────────────────────

// tableBuilderFactory holds a model-specific TableBuilder factory registered
// by EE packages via RegisterTableBuilder. If nil, the default OSS
// implementation is used.
var (
	tableBuilderMu      sync.RWMutex
	tableBuilderFactory func(pdf.DocAnalyzer) pdf.TableBuilder
)

// RegisterTableBuilder registers a TableBuilder factory for the PDF parser.
// EE packages call this from init() to inject EE-specific implementations.
func RegisterTableBuilder(factory func(pdf.DocAnalyzer) pdf.TableBuilder) {
	tableBuilderMu.Lock()
	tableBuilderFactory = factory
	tableBuilderMu.Unlock()
}

// NewTableBuilderFor creates the right TableBuilder, chosen by the registry.
// Checks the registry first for EE-registered implementations, falling back
// to the default OSS DeepDocTableBuilder. The inference client initializes its own labels.
func NewTableBuilderFor(doc pdf.DocAnalyzer) pdf.TableBuilder {
	tableBuilderMu.RLock()
	factory := tableBuilderFactory
	tableBuilderMu.RUnlock()
	if factory != nil {
		return factory(doc)
	}
	return tbl.NewDeepDocTableBuilder(doc)
}

// pageResult holds per-page output from extractPages.
type pageResult struct {
	pg       int
	ocrBoxes []pdf.TextBox
	chars    []pdf.TextChar
	ocrUsed  bool
	pageImg  image.Image
	err      error
}

// ParseRaw runs the full PDF extraction pipeline: chars → boxes →
// column assignment → text merge → vertical merge → sections.
//
// For documents larger than Config.BatchSize pages, processes in batches
// to bound memory usage (matching Python's batch_size=50).
//
// Returns a pdf.ParseResult containing sections, tables, page images, figures,
// and pipeline stage metrics. Parser itself remains stateless.
func (parser *Parser) ParseRaw(ctx context.Context, engine pdf.PDFEngine, docAnalyzer pdf.DocAnalyzer) (*pdf.ParseResult, error) {
	if engine == nil || (docAnalyzer == nil && !parser.Config.SkipOCR) {
		return nil, errors.New("PDF engine is required, and OCR requires a document analyzer")
	}
	p := parser.withAnalyzer(docAnalyzer)

	_, fromPage, toPage, err := p.normalizePageRange(engine)
	if err != nil {
		return nil, fmt.Errorf("page count: %w", err)
	}
	if toPage < fromPage {
		return &pdf.ParseResult{PageImages: make(map[int]image.Image)}, nil
	}

	totalPages := toPage - fromPage + 1
	batchSize := p.getBatchSize()

	prescanChars, prescanMedianH, prescanMedianW, isEnglish, scanNoise := p.prescanPages(ctx, engine, fromPage, toPage, totalPages)
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	outlines := p.extractOutlines(engine)

	if totalPages <= batchSize {
		result, err := p.processPages(ctx, engine, fromPage, toPage,
			prescanChars, prescanMedianH, prescanMedianW, isEnglish, scanNoise)
		if err != nil {
			return nil, err
		}
		result.Outlines = outlines
		return result, nil
	}

	result, err := p.processLargeDocument(ctx, engine, fromPage, toPage, batchSize,
		prescanChars, prescanMedianH, prescanMedianW, isEnglish, scanNoise)
	if err != nil {
		return nil, err
	}
	result.Outlines = outlines
	return result, nil
}

// ── ParseRaw helper functions ───────────────────────────────────────────────

// normalizePageRange normalizes the page range based on config and actual page count.
func (p *Parser) normalizePageRange(engine pdf.PDFEngine) (pageCount, fromPage, toPage int, err error) {
	pageCount, err = engine.PageCount()
	if err != nil {
		return 0, 0, 0, err
	}
	if pageCount <= 0 {
		return 0, 0, -1, nil
	}
	fromPage = p.Config.FromPage
	if fromPage < 0 {
		fromPage = 0
	} else if fromPage >= pageCount {
		fromPage = pageCount - 1
	}
	toPage = p.Config.ToPage
	if toPage < 0 || toPage >= pageCount {
		toPage = pageCount - 1
	}
	if toPage < fromPage {
		toPage = fromPage
	}
	return pageCount, fromPage, toPage, nil
}

// getBatchSize returns the batch size, defaulting to 50 if <= 0.
func (p *Parser) getBatchSize() int {
	batchSize := p.Config.BatchSize
	if batchSize <= 0 {
		batchSize = 50
	}
	return batchSize
}

// prescanPages extracts chars from all pages and computes median heights/widths.
func (p *Parser) prescanPages(ctx context.Context, engine pdf.PDFEngine, fromPage, toPage, totalPages int) (
	map[int][]pdf.TextChar, map[int]float64, map[int]float64, bool, bool,
) {
	prescanChars := make(map[int][]pdf.TextChar)
	prescanMedianH := make(map[int]float64)
	prescanMedianW := make(map[int]float64)

	for pg := fromPage; pg <= toPage; pg++ {
		if ctx.Err() != nil {
			break
		}
		chars, extractErr := engine.ExtractChars(pg)
		if extractErr != nil {
			slog.Warn("prescan: ExtractChars failed", "page", pg, "err", extractErr)
			chars = nil
		}
		prescanChars[pg] = chars
		prescanMedianH[pg] = util.MedianCharHeight(chars)
		prescanMedianW[pg] = util.MedianCharWidth(chars)
	}

	isEnglish := util.DetectEnglish(prescanChars, totalPages, p.SampleChars)
	scanNoise := util.IsScanNoise(util.FullTextFromChars(prescanChars))
	return prescanChars, prescanMedianH, prescanMedianW, isEnglish, scanNoise
}

// extractOutlines extracts the PDF outlines, returning nil on error.
func (p *Parser) extractOutlines(engine pdf.PDFEngine) []pdf.Outline {
	outlines, outlineErr := engine.Outlines()
	if outlineErr != nil {
		slog.Warn("Failed to extract PDF outlines; continuing without them", "err", outlineErr)
		outlines = nil
	}
	return outlines
}

// processLargeDocument processes a large document in batches.
func (p *parseRun) processLargeDocument(ctx context.Context, engine pdf.PDFEngine, fromPage, toPage, batchSize int,
	prescanChars map[int][]pdf.TextChar, prescanMedianH, prescanMedianW map[int]float64,
	isEnglish, scanNoise bool,
) (*pdf.ParseResult, error) {
	slog.Info("batched processing", "pages", toPage-fromPage+1, "batchSize", batchSize)
	result := &pdf.ParseResult{PageImages: make(map[int]image.Image)}

	for start := fromPage; start <= toPage; start += batchSize {
		if err := ctx.Err(); err != nil {
			return nil, fmt.Errorf("cancelled at batch starting page %d: %w", start, err)
		}
		end := min(start+batchSize-1, toPage)

		batchChars := make(map[int][]pdf.TextChar, end-start+1)
		batchMH := make(map[int]float64, end-start+1)
		batchMW := make(map[int]float64, end-start+1)
		for pg := start; pg <= end; pg++ {
			batchChars[pg] = prescanChars[pg]
			batchMH[pg] = prescanMedianH[pg]
			batchMW[pg] = prescanMedianW[pg]
		}

		batch, err := p.processPages(ctx, engine, start, end,
			batchChars, batchMH, batchMW, isEnglish, scanNoise)
		if err != nil {
			return nil, err
		}

		p.mergeBatchResults(result, batch)
	}
	return result, nil
}

// mergeBatchResults merges the batch result into the main result.
func (p *Parser) mergeBatchResults(result, batch *pdf.ParseResult) {
	result.PageErrors = errors.Join(result.PageErrors, batch.PageErrors)
	result.DLADebug = append(result.DLADebug, batch.DLADebug...)
	// Cell indices refer to the combined document's Tables slice.
	for i := range batch.TSRDebug {
		batch.TSRDebug[i].TableIndex += len(result.Tables)
	}
	result.TSRDebug = append(result.TSRDebug, batch.TSRDebug...)
	result.Sections = append(result.Sections, batch.Sections...)
	result.Tables = append(result.Tables, batch.Tables...)
	if result.PageImages == nil {
		result.PageImages = make(map[int]image.Image)
	}
	for pg, img := range batch.PageImages {
		result.PageImages[pg] = img
	}
	result.Metrics.BoxesInitial += batch.Metrics.BoxesInitial
	result.Metrics.BoxesTextMerge += batch.Metrics.BoxesTextMerge
	result.Metrics.BoxesVertMerge += batch.Metrics.BoxesVertMerge
	result.Metrics.BoxesFinal += batch.Metrics.BoxesFinal
	result.Metrics.TablesCount += batch.Metrics.TablesCount
}

// ── extractPages helper functions ───────────────────────────────────────────

func (p *parseRun) extractPages(ctx context.Context, engine pdf.PDFEngine,
	fromPage, toPage int,
	prescanChars map[int][]pdf.TextChar,
	medianHeights, medianWidths map[int]float64,
	pageImages map[int]image.Image,
) ([]pdf.TextBox, map[int][]pdf.TextChar, bool, error) {
	pageCount := toPage - fromPage + 1
	results := make([]pageResult, pageCount)

	sem, wg := p.setupPageConcurrency()

	for i := 0; i < pageCount; i++ {
		pg := fromPage + i
		chars := prescanChars[pg]

		if len(chars) > 0 && !util.IsGarbledPage(chars) {
			if err := ctx.Err(); err != nil {
				results[i] = pageResult{pg: pg, err: fmt.Errorf("cancelled before sync page %d: %w", pg, err)}
				continue
			}
			results[i] = p.processPageSync(ctx, engine, pg, chars, pageImages)
			continue
		}

		wg.Add(1)
		go func(i, pg int, chars []pdf.TextChar) {
			defer wg.Done()
			results[i] = p.processPageAsync(ctx, engine, pg, chars, sem)
		}(i, pg, chars)
	}
	wg.Wait()
	return p.collectPageResults(results, pageImages, medianHeights, medianWidths)
}

// setupPageConcurrency sets up the concurrency primitives for page processing.
func (p *Parser) setupPageConcurrency() (chan struct{}, *sync.WaitGroup) {
	maxConc := p.Config.MaxOCRConcurrency
	if maxConc <= 0 {
		maxConc = 1
	}
	return make(chan struct{}, maxConc), &sync.WaitGroup{}
}

// processPageSync processes a page synchronously (normal pages with non-garbled chars).
func (p *parseRun) processPageSync(ctx context.Context, engine pdf.PDFEngine, pg int, chars []pdf.TextChar,
	pageImages map[int]image.Image,
) pageResult {
	pageImg, renderErr := RenderPageToImage(engine, pg)
	if renderErr == nil && pageImg != nil {
		pageImages[pg] = pageImg
	} else if renderErr != nil {
		slog.Warn("processPageSync: RenderPageToImage failed", "page", pg, "err", renderErr)
	}

	ocrBoxes, updatedChars, ocrUsed, ocrErr := p.processPageBoxes(ctx, pageImg, chars, pg, renderErr, false)
	return pageResult{pg: pg, err: ocrErr, ocrBoxes: ocrBoxes, chars: updatedChars, ocrUsed: ocrUsed}
}

// processPageAsync processes a page asynchronously (garbled pages or scan pages).
func (p *parseRun) processPageAsync(ctx context.Context, engine pdf.PDFEngine, pg int, chars []pdf.TextChar,
	sem chan struct{},
) pageResult {
	select {
	case <-ctx.Done():
		return pageResult{pg: pg, err: ctx.Err()}
	case sem <- struct{}{}:
	}
	defer func() { <-sem }()

	pageImg, err := RenderPageToImage(engine, pg)
	if err != nil {
		return pageResult{pg: pg, err: err}
	}
	if err := ctx.Err(); err != nil {
		return pageResult{pg: pg, err: err}
	}

	ocrBoxes, updatedChars, ocrUsed, ocrErr := p.processPageBoxes(ctx, pageImg, chars, pg, nil, true)
	return pageResult{pg: pg, err: ocrErr, ocrBoxes: ocrBoxes, chars: updatedChars, ocrUsed: ocrUsed, pageImg: pageImg}
}

// processPageBoxes processes OCR box extraction for a page, shared between sync and async paths.
// Returns (ocrBoxes, updatedChars, ocrUsed). The updatedChars includes synthetic OCR
// chars appended when OCR detect+recognize succeeds — callers must use the returned
// chars slice, not the original, to get correct median/layout calculations.
func (p *parseRun) processPageBoxes(ctx context.Context, pageImg image.Image, chars []pdf.TextChar, pg int,
	renderErr error, isAsync bool,
) ([]pdf.TextBox, []pdf.TextChar, bool, error) {
	var ocrErr error
	var ocrBoxes []pdf.TextBox
	ocrUsed := false

	if !p.Config.SkipOCR {
		if isAsync {
			ocrBoxes, ocrErr = scanPageText(ctx, pageImg, p.analyzer, pg)
			if ocrBoxes != nil {
				for j := range ocrBoxes {
					for _, r := range ocrBoxes[j].Text {
						chars = append(chars, pdf.TextChar{Text: string(r), PageNumber: pg})
						break
					}
				}
				ocrUsed = true
			}
			if !ocrUsed && len(chars) > 0 {
				ocrBoxes = ocrMergeChars(ctx, pageImg, chars, p.analyzer, pg)
				if ocrBoxes != nil {
					ocrUsed = true
				}
			}
		} else {
			if renderErr == nil && pageImg != nil {
				ocrBoxes = ocrMergeChars(ctx, pageImg, chars, p.analyzer, pg)
				if ocrBoxes != nil {
					ocrUsed = true
				}
			}
		}
	}

	if !ocrUsed && len(chars) > 0 {
		if ocrBoxes == nil {
			ocrBoxes = lyt.CharsToBoxes(chars, pg, p.Config.SortByTop)
		}
	}

	return ocrBoxes, chars, ocrUsed, ocrErr
}

// collectPageResults collects and merges the per-page results.
func (p *Parser) collectPageResults(results []pageResult, pageImages map[int]image.Image,
	medianHeights, medianWidths map[int]float64,
) ([]pdf.TextBox, map[int][]pdf.TextChar, bool, error) {
	var boxes []pdf.TextBox
	pageChars := make(map[int][]pdf.TextChar)
	ocrUsedAny := false
	var errs []error

	for _, r := range results {
		if r.err != nil {
			slog.Warn("page OCR failed", "page", r.pg, "err", r.err)
			errs = append(errs, fmt.Errorf("page %d: %w", r.pg, r.err))
		}
		if r.ocrUsed {
			boxes = append(boxes, r.ocrBoxes...)
			ocrUsedAny = true
		} else if len(r.ocrBoxes) > 0 {
			boxes = append(boxes, r.ocrBoxes...)
		}
		if r.pageImg != nil {
			pageImages[r.pg] = r.pageImg
		}
		pageChars[r.pg] = r.chars
		if r.ocrUsed {
			medianHeights[r.pg] = util.MedianCharHeight(r.chars)
			medianWidths[r.pg] = util.MedianCharWidth(r.chars)
		}
	}
	return boxes, pageChars, ocrUsedAny, errors.Join(errs...)
}

// retryScanNoise re-runs OCR on all pages when prescan detects scan noise,
// overwriting page-level state with fresh detect+recognize results.
func (p *parseRun) retryScanNoise(ctx context.Context, engine pdf.PDFEngine,
	fromPage, toPage int,
	pageImages map[int]image.Image,
	pageChars map[int][]pdf.TextChar,
	medianHeights, medianWidths map[int]float64,
	ocrUsedAny bool,
) ([]pdf.TextBox, map[int][]pdf.TextChar, bool) {
	slog.Warn("scan noise: OCR retry", "from", fromPage, "to", toPage)
	var boxes []pdf.TextBox
	for pg := fromPage; pg <= toPage; pg++ {
		if ctx.Err() != nil {
			break
		}
		img := pageImages[pg]
		if img == nil {
			var err error
			img, err = RenderPageToImage(engine, pg)
			if err != nil {
				slog.Warn("scan noise: page render failed", "page", pg, "err", err)
				continue
			}
			pageImages[pg] = img
		}
		ocrBoxes := ocrDetectAndRecognize(ctx, img, p.analyzer, pg, "scan page")
		if ocrBoxes == nil {
			slog.Warn("scan noise: page OCR empty", "page", pg)
			continue
		}
		boxes = append(boxes, ocrBoxes...)
		var chars []pdf.TextChar
		for _, b := range ocrBoxes {
			for _, r := range b.Text {
				chars = append(chars, pdf.TextChar{Text: string(r), Top: b.Top, Bottom: b.Bottom, PageNumber: pg})
				break
			}
		}
		pageChars[pg] = chars
		medianHeights[pg] = util.MedianCharHeight(chars)
		medianWidths[pg] = util.MedianCharWidth(chars)
	}
	slog.Debug("scan noise OCR retry complete", "pages", toPage-fromPage+1, "boxes", len(boxes))
	return boxes, pageChars, true
}

// retryZoom re-renders pages at higher resolution and re-runs OCR when the
// initial extraction produced zero boxes.  Box coordinates are scaled back
// to Config.Zoom space.  Matches Python's __images__ retry.
func (p *parseRun) retryZoom(ctx context.Context, engine pdf.PDFEngine,
	fromPage, toPage int,
	pageImages map[int]image.Image,
	boxes []pdf.TextBox, ocrUsedAny bool,
) ([]pdf.TextBox, bool) {
	retryZoom := p.Config.Zoom * pdf.DlaScale
	retryDPI := retryZoom * 72
	slog.Info("zoom retry: re-rendering", "oldZoom", p.Config.Zoom, "newZoom", retryZoom)
	for pg := fromPage; pg <= toPage; pg++ {
		if ctx.Err() != nil {
			break
		}
		img, err := engine.RenderPageImage(pg, retryDPI)
		if err != nil {
			slog.Warn("zoom retry: render failed", "page", pg, "err", err)
			continue
		}
		pageImages[pg] = img
		// Downstream DLA/TSR assumes pdf.DlaDPI. Re-render at standard
		// resolution so layout coordinates are scaled correctly.
		if retryDPI != pdf.DlaDPI {
			if dlaImg, dlaErr := engine.RenderPageImage(pg, pdf.DlaDPI); dlaErr == nil {
				pageImages[pg] = dlaImg
			}
		}
		ocrBoxes := ocrDetectAndRecognize(ctx, img, p.analyzer, pg, "zoom retry")
		if ocrBoxes == nil {
			continue
		}
		scaleFactor := retryZoom / p.Config.Zoom
		for i := range ocrBoxes {
			ocrBoxes[i].X0 /= scaleFactor
			ocrBoxes[i].X1 /= scaleFactor
			ocrBoxes[i].Top /= scaleFactor
			ocrBoxes[i].Bottom /= scaleFactor
		}
		boxes = append(boxes, ocrBoxes...)
		ocrUsedAny = true
	}
	return boxes, ocrUsedAny
}

// buildLayout runs the DLA → TSR → Column → TextMerge → VM → pdf.Section
// pipeline in the order used by Python's _parse_loaded_window_into_bboxes.
func (p *parseRun) buildLayout(ctx context.Context,
	result *pdf.ParseResult, engine pdf.PDFEngine,
	boxes []pdf.TextBox, pageChars map[int][]pdf.TextChar,
	medianHeights, medianWidths map[int]float64,
	fromPage, toPage int, ocrUsedAny bool, isEnglish bool,
) error {
	result.Metrics.BoxesInitial = len(boxes)

	if p.analyzer != nil {
		result.Tables, boxes = p.enrichWithDeepDoc(ctx, result, engine, boxes, result.PageImages)
	}
	result.Metrics.TablesCount = len(result.Tables)
	if err := ctx.Err(); err != nil {
		return err
	}

	boxes = lyt.AssignColumn(boxes, p.Config.Zoom)
	boxes = lyt.TextMerge(boxes, medianHeights, p.Config.Zoom)
	result.Metrics.BoxesTextMerge = len(boxes)

	lyt.SortByPageThenY(boxes, p.Config.SortByTop)

	if ocrUsedAny {
		isEnglish = util.DetectEnglish(pageChars, toPage-fromPage+1, p.SampleChars)
	}
	boxes = lyt.NaiveVerticalMerge(boxes, medianHeights, medianWidths, isEnglish)
	result.Metrics.BoxesVertMerge = len(boxes)
	if err := ctx.Err(); err != nil {
		return err
	}

	boxes = tbl.ExtractTableAndReplace(boxes, result.Tables)
	boxes = tbl.ConsolidateFigures(boxes)

	pageHeights := make(map[int]float64, len(result.PageImages))
	for pg, img := range result.PageImages {
		pageHeights[pg] = float64(img.Bounds().Dy()) / p.Config.Zoom
	}
	result.Sections = lyt.BoxesToSections(boxes, pageHeights)
	result.Metrics.BoxesFinal = len(result.Sections)
	result.Sections = tbl.MergeCaptions(result.Sections, result.Figures())
	return nil
}

// processPages runs the full pipeline on pages [fromPage, toPage].
// prescanChars provides pre-extracted chars (avoids double extraction).
func (p *parseRun) processPages(ctx context.Context, engine pdf.PDFEngine,
	fromPage, toPage int,
	prescanChars map[int][]pdf.TextChar,
	medianHeights, medianWidths map[int]float64,
	isEnglish, isScanNoiseDoc bool,
) (*pdf.ParseResult, error) {
	result := &pdf.ParseResult{PageImages: make(map[int]image.Image)}

	// 1. OCR extraction — per-page detect + recognize + char merge.
	boxes, pageChars, ocrUsedAny, ocrErr := p.extractPages(ctx, engine,
		fromPage, toPage, prescanChars,
		medianHeights, medianWidths, result.PageImages)
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	result.PageErrors = ocrErr
	// 2. Scan noise retry — re-OCR all pages when prescan detects scan noise.
	if isScanNoiseDoc && !p.Config.SkipOCR {
		boxes, pageChars, ocrUsedAny = p.retryScanNoise(ctx, engine,
			fromPage, toPage, result.PageImages,
			pageChars, medianHeights, medianWidths, ocrUsedAny)
	}

	// 3. Zoom retry — re-render at higher resolution if OCR produced zero boxes.
	if len(boxes) == 0 && ocrErr == nil && p.Config.Zoom > 0 && p.Config.Zoom < 9 && !p.Config.SkipOCR {
		boxes, ocrUsedAny = p.retryZoom(ctx, engine, fromPage, toPage,
			result.PageImages, boxes, ocrUsedAny)
	}

	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if len(boxes) == 0 {
		return result, nil
	}

	// 4. Layout pipeline — DLA → TSR → Column → TextMerge → VM → Sections.
	if err := p.buildLayout(ctx, result, engine, boxes, pageChars,
		medianHeights, medianWidths, fromPage, toPage, ocrUsedAny, isEnglish); err != nil {
		return nil, fmt.Errorf("buildLayout: %w", err)
	}
	// 5. Crop section images from page renders.
	p.fillSectionImages(result)

	return result, nil
}

// fillSectionImages populates result.Sections[i].Image with cropped
// page images. Table sections are matched to their TableItem image;
// figure sections try DLA-aware cropping first, then fall back to
// position-tag-based cropping.
func (p *parseRun) fillSectionImages(result *pdf.ParseResult) {
	if len(result.PageImages) == 0 {
		return
	}
	// Build lookup: DLA region -> table image (base64).
	tableImgByRegion := make(map[string]string, len(result.Tables))
	for _, tbl := range result.Tables {
		if tbl.ImageB64 == "" {
			continue
		}
		pg := 0
		if len(tbl.Positions) > 0 && len(tbl.Positions[0].PageNumbers) > 0 {
			pg = tbl.Positions[0].PageNumbers[0]
		}
		key := fmt.Sprintf("%d_%.1f_%.1f_%.1f_%.1f",
			pg, tbl.RegionLeft, tbl.RegionRight, tbl.RegionTop, tbl.RegionBottom)
		tableImgByRegion[key] = tbl.ImageB64
	}
	for i := range result.Sections {
		if result.Sections[i].LayoutType == pdf.LayoutTypeTable {
			if img, ok := matchTableImage(&result.Sections[i], tableImgByRegion); ok {
				result.Sections[i].Image = img
				continue
			}
		}
		// Try DLA-aware cropping for figure sections (matching Python's
		// cropout which uses DLA region boundaries instead of text boxes).
		if result.Sections[i].LayoutType == pdf.LayoutTypeFigure && len(result.Sections[i].Positions) > 0 {
			if dlaImg := util.CropSectionByDLA(result.Sections[i], result.DLADebug, result.PageImages); dlaImg != "" {
				result.Sections[i].Image = dlaImg
				continue
			}
		}
		img := util.CropSectionImage(result.Sections[i].PositionTag, result.PageImages, p.Config.Zoom)
		result.Sections[i].Image = img
		if img == "" && result.Sections[i].Text != "" {
			tag := result.Sections[i].PositionTag
			slog.Warn("cropSectionImage empty for non-empty section",
				"section", i, "posTag", tag[:min(80, len(tag))])
		}
	}
}

func matchTableImage(sec *pdf.Section, tableImgByRegion map[string]string) (string, bool) {
	pg := 0
	if len(sec.Positions) > 0 {
		pos := sec.Positions[0]
		if len(pos.PageNumbers) > 0 {
			pg = pos.PageNumbers[0]
		}
		key := fmt.Sprintf("%d_%.1f_%.1f_%.1f_%.1f", pg, pos.Left, pos.Right, pos.Top, pos.Bottom)
		if img, ok := tableImgByRegion[key]; ok {
			return img, true
		}
		return "", false
	}
	if sec.TableItem != nil {
		if len(sec.TableItem.Positions) > 0 && len(sec.TableItem.Positions[0].PageNumbers) > 0 {
			pg = sec.TableItem.Positions[0].PageNumbers[0]
		}
		key := fmt.Sprintf("%d_%.1f_%.1f_%.1f_%.1f", pg,
			sec.TableItem.RegionLeft, sec.TableItem.RegionRight,
			sec.TableItem.RegionTop, sec.TableItem.RegionBottom)
		if img, ok := tableImgByRegion[key]; ok {
			return img, true
		}
	}
	return "", false
}
