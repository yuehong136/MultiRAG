package component

import (
	"gorm.io/gorm"

	"context"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"sync"

	modelModule "multirag/internal/entity/models"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/utility"
)

type pdfVisionPage struct {
	PageNumber int
	WidthPts   float64
	HeightPts  float64
	ImageURL   string
}

var (
	pdfVisionPromptLoader  = loadPDFVisionPrompt
	pdfVisionPageRenderer  = defaultRenderPDFVisionPages
	pdfVisionModelResolver = resolvePDFVisionModel
	pdfVisionChatInvoker   = defaultPDFVisionChatInvoker
)

var (
	pdfVisionPromptCache   = make(map[string]string)
	pdfVisionPromptCacheMu sync.RWMutex
)

type pdfOCRResolverKey struct{}
type pdfOCRResolver func(context.Context, *gorm.DB, string, string) (method, endpoint, key string, options map[string]any, err error)

// WithPDFOCRModelResolver injects the worker's tenant-scoped OCR binding.
func WithPDFOCRModelResolver(ctx context.Context, resolve pdfOCRResolver) context.Context {
	return context.WithValue(ctx, pdfOCRResolverKey{}, resolve)
}

type pdfVisionResolverKey struct{}
type pdfVisionResolver func(context.Context, *gorm.DB, string, string) (modelModule.ModelDriver, string, *modelModule.APIConfig, error)

// WithPDFVisionModelResolver injects the tenant-aware binding at the worker
// boundary. A pipeline without this binding cannot select a provider itself.
func WithPDFVisionModelResolver(ctx context.Context, resolve pdfVisionResolver) context.Context {
	return context.WithValue(ctx, pdfVisionResolverKey{}, resolve)
}

func resolvePDFVisionModel(ctx context.Context, db *gorm.DB, tenantID, modelID string) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
	resolve, _ := ctx.Value(pdfVisionResolverKey{}).(pdfVisionResolver)
	if resolve == nil {
		return nil, "", nil, fmt.Errorf("missing tenant PDF vision model resolver")
	}
	return resolve(ctx, db, tenantID, modelID)
}

// maybeDispatchPDFVisionEnhancement describes embedded images only for
// structured PDF output. Whole-page vision parsers do not take this path.
func maybeDispatchPDFVisionEnhancement(ctx context.Context, db *gorm.DB, fileType utility.FileType, dispatched parserDispatchResult, inputs map[string]any, setup schema.ParserSetup) (parserDispatchResult, bool, error) {
	if fileType != utility.FileTypePDF || dispatched.OutputFormat != "json" || setup["flatten_media_to_text"] == true {
		return dispatched, false, nil
	}
	var modelID string
	if raw := setup["vlm"]; raw != nil {
		selection, ok := raw.(map[string]any)
		if !ok || selection["enabled"] == false {
			return dispatched, false, nil
		}
		if value, has := selection["llm_id"]; has {
			name, ok := value.(string)
			if !ok {
				return dispatched, false, nil
			}
			modelID = strings.TrimSpace(name)
		}
	}
	return enhanceDocumentFigures(ctx, db, dispatched, inputs, modelID)
}

func maybeDispatchPDFVision(
	ctx context.Context,
	db *gorm.DB,
	fileType utility.FileType,
	filename string,
	binary []byte,
	inputs map[string]any,
	setups map[string]schema.ParserSetup,
) (parserDispatchResult, bool, error) {
	if fileType != utility.FileTypePDF {
		return parserDispatchResult{}, false, nil
	}
	setup, ok := setups["pdf"]
	if !ok {
		return parserDispatchResult{}, false, nil
	}
	if err := ctx.Err(); err != nil {
		return parserDispatchResult{}, true, err
	}
	scope, scoped := ctx.Value(taskDocumentKey{}).(taskDocument)
	if scoped {
		// A tenant-supplied pipeline must not redirect stored documents or
		// attach arbitrary credentials. Workers use deployment-configured URLs.
		for _, key := range []string{
			"docling_server_url", "docling_api_key", "mineru_apiserver", "mineru_api_key",
			"opendataloader_apiserver", "opendataloader_api_key", "paddleocr_base_url", "paddleocr_api_key",
			"mistral_ocr_base_url", "mistral_ocr_api_key", "somark_base_url", "somark_api_key", "tcadp_apiserver", "tcadp_api_key",
		} {
			if value, ok := setup[key].(string); ok && strings.TrimSpace(value) != "" {
				return parserDispatchResult{}, true, fmt.Errorf("Parser: scoped PDF tasks cannot override %s", key)
			}
		}
	}
	modelID, useVision := resolvePDFVisionModelID(setup)
	if !useVision {
		method := strings.TrimSpace(getStringOr(setup, "parse_method", ""))
		if method == "" {
			method = strings.TrimSpace(getStringOr(setup, "layout_recognizer", ""))
		}
		if strings.EqualFold(method, "mistral ocr") || strings.HasSuffix(strings.ToLower(method), "@mistral ocr") {
			modelID, useVision = method, true
		}
	}
	if !useVision {
		return parserDispatchResult{}, false, nil
	}
	tenantID := getStringOr(inputs, "tenant_id", "")
	if scoped {
		_, kb, err := lookupDocument(ctx, db, scope.documentID)
		if err != nil {
			return parserDispatchResult{}, true, err
		}
		tenantID = kb.TenantID
	}
	if tenantID == "" {
		return parserDispatchResult{}, true, fmt.Errorf(
			`Parser: pdf parse_method %q requires tenant_id to resolve IMAGE2TEXT model`, modelID)
	}
	if strings.EqualFold(modelID, "mistral ocr") || strings.HasSuffix(strings.ToLower(modelID), "@mistral ocr") {
		res, err := dispatchMistralPDF(ctx, db, filename, binary, tenantID, modelID, setup)
		return res, true, err
	}
	if id := strings.TrimPrefix(modelID, "model:"); modelModule.IsRegisteredModelID(id) {
		resolve, _ := ctx.Value(pdfOCRResolverKey{}).(pdfOCRResolver)
		if resolve == nil {
			return parserDispatchResult{}, true, fmt.Errorf("missing tenant PDF model resolver")
		}
		method, endpoint, key, options, err := resolve(ctx, db, tenantID, id)
		if err != nil {
			return parserDispatchResult{}, true, err
		}
		if method == "mistral ocr" {
			res, err := dispatchMistralPDF(ctx, db, filename, binary, tenantID, modelID, setup)
			return res, true, err
		}
		if method != "" {
			// Credentials belong to this invocation only. The reusable DSL,
			// logs and file metadata keep the public selection.
			private := maps.Clone(setup)
			maps.Copy(private, options)
			private["parse_method"] = method
			switch method {
			case "mineru", "opendataloader":
				private[method+"_apiserver"] = endpoint
			case "somark", "paddleocr":
				private[method+"_base_url"] = endpoint
			default:
				return parserDispatchResult{}, true, fmt.Errorf("unsupported registered PDF parser")
			}
			private[method+"_api_key"] = key
			res := dispatchParse(ctx, fileType, filename, binary, map[string]schema.ParserSetup{"pdf": private})
			if err := ctx.Err(); err != nil {
				return parserDispatchResult{}, true, err
			}
			if res.Err != nil {
				return parserDispatchResult{}, true, fmt.Errorf("registered PDF parser failed")
			}
			res.File["parse_method"] = modelID
			return res, true, nil
		}
		modelID = "model:" + id
	}
	res, err := dispatchPDFVision(ctx, db, filename, binary, tenantID, modelID, setup)
	if err != nil {
		return parserDispatchResult{}, true, err
	}
	return res, true, nil
}

func resolvePDFVisionModelID(setup schema.ParserSetup) (string, bool) {
	if setup == nil {
		return "", false
	}
	// An explicit registered ID must reach tenant authorization, even if
	// a saved setup still contains a previous MinerU layout.
	if raw, _ := setup["parse_method"].(string); modelModule.IsRegisteredModelID(strings.TrimPrefix(strings.TrimSpace(raw), "model:")) {
		return strings.TrimSpace(raw), true
	}
	// Older layouts can name a MinerU instance or a deployment suffix.
	layout, _ := setup["layout_recognizer"].(string)
	normalized := strings.ToLower(strings.TrimSpace(layout))
	if strings.HasPrefix(normalized, "mineru") || strings.Contains(normalized, "@mineru") {
		return "", false
	}
	if raw, ok := setup["parse_method"].(string); ok {
		method := strings.TrimSpace(raw)
		if method != "" {
			return method, !isNamedPDFParseMethod(method)
		}
	}
	if raw, ok := setup["layout_recognizer"].(string); ok {
		method := strings.TrimSpace(raw)
		if method == "" || strings.EqualFold(method, "plain text") || strings.EqualFold(method, "plaintext") {
			return "", false
		}
		if !isNamedPDFParseMethod(method) {
			return method, true
		}
	}
	return "", false
}

func isNamedPDFParseMethod(raw string) bool {
	method := strings.ToLower(strings.TrimSpace(raw))
	switch {
	case strings.HasSuffix(method, "@mistral ocr"), strings.HasSuffix(method, "@mineru"),
		strings.HasSuffix(method, "@paddleocr"),
		strings.HasSuffix(method, "@somark"),
		strings.HasSuffix(method, "@opendataloader"):
		return true
	}
	switch method {
	case "mistral ocr", "deepdoc", "plain text", "plain_text", "plaintext", "mineru", "paddleocr", "docling", "opendataloader", "somark", "tcadp", "tcadp parser", "tcadp_parser":
		return true
	}
	return false
}

func dispatchPDFVision(
	ctx context.Context,
	db *gorm.DB,
	filename string,
	binary []byte,
	tenantID string,
	modelID string,
	setup schema.ParserSetup,
) (parserDispatchResult, error) {
	pages, err := utility.NormalizePDFPages(setup["pages"])
	if err != nil {
		return parserDispatchResult{}, fmt.Errorf("Parser: pdf vision: %w", err)
	}
	driver, resolvedModelName, apiConfig, err := pdfVisionModelResolver(ctx, db, tenantID, modelID)
	if err != nil {
		return parserDispatchResult{}, fmt.Errorf("Parser: pdf vision model %q: %w", modelID, err)
	}
	promptTemplate, err := pdfVisionPromptLoader("vision_llm_describe_prompt")
	if err != nil {
		return parserDispatchResult{}, fmt.Errorf("Parser: load vision prompt: %w", err)
	}

	// Resolve the binding first. Render one page at a time so large PDFs
	// do not keep every encoded image alive during model inference.
	var items []map[string]any
	var markdownParts []string
	err = pdfVisionPageRenderer(ctx, binary, pages, func(page pdfVisionPage) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		prompt := renderPDFVisionPrompt(promptTemplate, page.PageNumber)
		resp, err := pdfVisionChatInvoker(ctx, driver, resolvedModelName, buildPDFVisionMessages(prompt, page.ImageURL), apiConfig)
		if err != nil {
			return fmt.Errorf("Parser: pdf vision page %d: %w", page.PageNumber, err)
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if resp == nil || resp.Answer == nil {
			return fmt.Errorf("Parser: missing pdf vision response for page %d", page.PageNumber)
		}
		text := strings.TrimSpace(*resp.Answer)
		positions := [][]any{{page.PageNumber, 0.0, page.WidthPts, 0.0, page.HeightPts}}
		items = append(items, map[string]any{
			"text":           text,
			"doc_type_kwd":   "text",
			"page_number":    page.PageNumber,
			"_pdf_positions": positions,
			"positions":      positions,
		})
		if text != "" {
			markdownParts = append(markdownParts, text)
		}
		return nil
	})
	if err != nil {
		return parserDispatchResult{}, fmt.Errorf("Parser: pdf vision: %w", err)
	}

	outputFormat := "json"
	if v, ok := setup["output_format"].(string); ok && strings.TrimSpace(v) != "" {
		outputFormat = strings.ToLower(strings.TrimSpace(v))
	}
	fileMeta := map[string]any{
		"name":         filename,
		"page_count":   len(items),
		"outline":      []map[string]any{},
		"parse_method": modelID,
	}
	switch outputFormat {
	case "json":
		return parserDispatchResult{
			OutputFormat: "json",
			File:         fileMeta,
			JSON:         items,
		}, nil
	case "markdown":
		return parserDispatchResult{
			OutputFormat: "markdown",
			File:         fileMeta,
			Markdown:     strings.TrimSpace(strings.Join(markdownParts, "\n\n")),
		}, nil
	default:
		return parserDispatchResult{}, fmt.Errorf("Parser: unsupported PDF output_format %q for vision parse_method %q", outputFormat, modelID)
	}
}

func buildPDFVisionMessages(prompt string, imageURL string) []modelModule.Message {
	return []modelModule.Message{{
		Role: "user",
		Content: []any{
			map[string]any{"type": "text", "text": prompt},
			map[string]any{"type": "image_url", "image_url": map[string]any{"url": imageURL}},
		},
	}}
}

func defaultPDFVisionChatInvoker(ctx context.Context,
	driver modelModule.ModelDriver,
	modelName string,
	messages []modelModule.Message,
	apiConfig *modelModule.APIConfig,
) (*modelModule.ChatResponse, error) {
	vision := true
	return driver.ChatWithMessages(ctx, modelName, messages, apiConfig, &modelModule.ChatConfig{Vision: &vision}, nil)
}

func loadPDFVisionPrompt(name string) (string, error) {
	pdfVisionPromptCacheMu.RLock()
	if cached, ok := pdfVisionPromptCache[name]; ok {
		pdfVisionPromptCacheMu.RUnlock()
		return cached, nil
	}
	pdfVisionPromptCacheMu.RUnlock()

	baseDir, err := pdfVisionPromptsBaseDir()
	if err != nil {
		return "", err
	}
	promptPath := filepath.Join(baseDir, "core", "prompts", fmt.Sprintf("%s.md", name))
	content, err := os.ReadFile(promptPath)
	if err != nil {
		return "", fmt.Errorf("prompt file %q not found: %w", name, err)
	}
	cached := strings.TrimSpace(string(content))
	pdfVisionPromptCacheMu.Lock()
	pdfVisionPromptCache[name] = cached
	pdfVisionPromptCacheMu.Unlock()
	return cached, nil
}

func pdfVisionPromptsBaseDir() (string, error) {
	dir, err := os.Getwd()
	if err != nil {
		return "", err
	}
	for {
		if info, err := os.Stat(filepath.Join(dir, "core", "prompts")); err == nil && info.IsDir() {
			return dir, nil
		}
		next := filepath.Dir(dir)
		if next == dir {
			return "", fmt.Errorf("core/prompts not found")
		}
		dir = next
	}
}

func renderPDFVisionPrompt(template string, page int) string {
	rendered := strings.ReplaceAll(template, "{{ page }}", fmt.Sprintf("%d", page))
	rendered = strings.ReplaceAll(rendered, "{{page}}", fmt.Sprintf("%d", page))
	return rendered
}
