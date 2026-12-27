//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package component

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"

	"gorm.io/gorm"

	"multirag/internal/entity"
	modelModule "multirag/internal/entity/models"
	"multirag/internal/utility"
)

var (
	docxVisionPromptBuilder      = buildDOCXVisionPrompt
	visionChatInvoker            = defaultVisionChatInvoker
	docxVisionConcurrency   uint = 10
)

const (
	docxVisionPromptFile            = "vision_llm_figure_describe_prompt.md"
	docxVisionPromptWithContextFile = "vision_llm_figure_describe_prompt_with_context.md"
)

var (
	docxVisionPromptsBase string
	docxVisionPromptsOnce sync.Once
	docxVisionPromptCache = make(map[string]string)
	docxVisionPromptMu    sync.RWMutex
)

// maybeDispatchDOCXVision preserves the order of embedded figures. It writes
// completed descriptions only after all optional vision requests finish.
func maybeDispatchDOCXVision(ctx context.Context, db *gorm.DB,
	fileType utility.FileType,
	dispatched parserDispatchResult,
	inputs map[string]any,
) (parserDispatchResult, bool, error) {
	if fileType != utility.FileTypeDOCX {
		return dispatched, false, nil
	}
	return enhanceDocumentFigures(ctx, db, dispatched, inputs, "")
}

// enhanceDocumentFigures schedules only sections that already carry an image.
// Applying results after all calls finish keeps cancellation atomic.
func enhanceDocumentFigures(ctx context.Context, db *gorm.DB, dispatched parserDispatchResult, inputs map[string]any, modelID string) (parserDispatchResult, bool, error) {
	if dispatched.Err != nil || (dispatched.OutputFormat != "markdown" && dispatched.OutputFormat != "json") {
		return dispatched, false, nil
	}
	figs, hasFigures := extractDOCXFiguresFromDispatch(dispatched)
	if !hasFigures {
		return dispatched, false, nil
	}

	tenantID := mediaTenantID(ctx, inputs)
	if tenantID == "" {
		return dispatched, false, nil
	}

	if err := ctx.Err(); err != nil {
		return dispatched, false, err
	}
	var driver modelModule.ModelDriver
	var apiConfig *modelModule.APIConfig
	var modelName string
	var err error
	if modelID != "" {
		// The caller-supplied tenant must never establish authorization.
		owner, _ := ctx.Value(mediaTenantKey{}).(string)
		if owner != tenantID {
			return dispatched, false, nil
		}
		if modelModule.IsRegisteredModelID(modelID) {
			modelID = "model:" + modelID
		}
		driver, modelName, apiConfig, err = resolvePDFVisionModel(ctx, db, owner, modelID)
	} else {
		driver, modelName, apiConfig, err = resolveTenantModelByType(ctx, db, tenantID, entity.ModelTypeImage2Text)
	}
	if err != nil || driver == nil || apiConfig == nil {
		// Vision is optional. Preserve document content without a model.
		return dispatched, false, ctx.Err()
	}
	metadata, _ := dispatched.File["figures"].([]map[string]any)
	descriptions := make([]string, len(figs))
	var wg sync.WaitGroup
	sem := make(chan struct{}, max(docxVisionConcurrency, 1))
	for i, fig := range figs {
		if ctx.Err() != nil {
			break
		}
		sem <- struct{}{}
		wg.Add(1)
		go func(idx int, f map[string]any) {
			defer wg.Done()
			defer func() { <-sem }()
			if ctx.Err() != nil {
				return
			}
			imageB64, _ := f["image"].(string)
			source := f
			if idx < len(metadata) && metadata[idx]["image"] == imageB64 {
				source = metadata[idx]
			}
			ctxAbove, _ := source["context_above"].(string)
			ctxBelow, _ := source["context_below"].(string)

			if imageB64 == "" {
				return
			}

			prompt, err := docxVisionPromptBuilder(ctxAbove, ctxBelow)
			if err != nil {
				return
			}

			messages := buildVisionMessages(prompt, imageB64)
			cfg := *apiConfig
			if cfg.Context == nil {
				cfg.Context = ctx
			}
			resp, err := visionChatInvoker(ctx, driver, modelName, messages, &cfg)
			if err != nil {
				return
			}
			descriptions[idx] = extractDOCXVisionAnswer(resp)
		}(i, fig)
	}
	wg.Wait()
	if err := ctx.Err(); err != nil {
		return dispatched, false, err
	}
	if dispatched.OutputFormat == "json" {
		changed := false
		for i, description := range descriptions {
			if description == "" {
				continue
			}
			text, _ := figs[i]["text"].(string)
			if text != "" {
				text += "\n"
			}
			figs[i]["text"] = text + description
			changed = true
		}
		return dispatched, changed, nil
	}

	// Insert each description at the figure's position in the markdown,
	// matching Python's `chunks[idx]["text"] += description`.
	// Figures carry a "marker" (text immediately before the image) to
	// locate the insertion point. Process in reverse order so earlier
	// insertions don't shift later markers.
	md := dispatched.Markdown
	type indexedDesc struct {
		idx, order int
		desc       string
	}
	var inserts []indexedDesc
	for i, d := range descriptions {
		if d = strings.TrimSpace(d); d == "" {
			continue
		}
		marker, _ := figs[i]["marker"].(string)
		if marker != "" {
			if pos := strings.LastIndex(md, marker); pos >= 0 {
				inserts = append(inserts, indexedDesc{order: i, idx: pos + len(marker), desc: d})
				continue
			}
		}
		// Fallback: try context_above as a search anchor.
		if ctx, _ := figs[i]["context_above"].(string); ctx != "" {
			if pos := strings.LastIndex(md, ctx); pos >= 0 {
				inserts = append(inserts, indexedDesc{order: i, idx: pos + len(ctx), desc: d})
				continue
			}
		}
		// No anchor found — append to end.
		inserts = append(inserts, indexedDesc{order: i, idx: len(md), desc: "\n\n" + d})
	}
	// Sort descending by position for stable insertion.
	sort.Slice(inserts, func(a, b int) bool {
		// Apply coincident anchors in reverse source order as well.
		if inserts[a].idx == inserts[b].idx {
			return inserts[a].order > inserts[b].order
		}
		return inserts[a].idx > inserts[b].idx
	})
	for _, ins := range inserts {
		desc := ins.desc
		if !strings.HasPrefix(desc, "\n") {
			desc = "\n\n" + desc
		}
		md = md[:ins.idx] + desc + md[ins.idx:]
	}
	dispatched.Markdown = md

	return dispatched, len(inserts) > 0, nil
}

func extractDOCXFiguresFromDispatch(dispatched parserDispatchResult) ([]map[string]any, bool) {
	if dispatched.OutputFormat == "json" {
		var targets []map[string]any
		for _, item := range dispatched.JSON {
			category, _ := item["doc_type_kwd"].(string)
			image, _ := item["image"].(string)
			if (category == "image" || category == "table") && strings.TrimSpace(image) != "" {
				targets = append(targets, item)
			}
		}
		return targets, len(targets) > 0
	}
	list, _ := dispatched.File["figures"].([]map[string]any)
	return list, len(list) > 0
}

// buildDOCXVisionPrompt loads the figure-describe prompt template
// and, when context text is available, renders it with the
// with-context variant. Mirrors Python:
//
//	if context_above or context_below:
//	    prompt = vision_llm_figure_describe_prompt_with_context(context_above, context_below)
//	else:
//	    prompt = vision_llm_figure_describe_prompt()
func buildDOCXVisionPrompt(contextAbove, contextBelow string) (string, error) {
	hasContext := strings.TrimSpace(contextAbove) != "" || strings.TrimSpace(contextBelow) != ""

	var templateName string
	if hasContext {
		templateName = docxVisionPromptWithContextFile
	} else {
		templateName = docxVisionPromptFile
	}

	template, err := loadDOCXVisionPromptFile(templateName)
	if err != nil {
		return "", err
	}

	if hasContext {
		template = strings.ReplaceAll(template, "{{ context_above }}", contextAbove)
		template = strings.ReplaceAll(template, "{{ context_below }}", contextBelow)
	}
	return template, nil
}

func loadDOCXVisionPromptFile(filename string) (string, error) {
	docxVisionPromptMu.RLock()
	if cached, ok := docxVisionPromptCache[filename]; ok {
		docxVisionPromptMu.RUnlock()
		return cached, nil
	}
	docxVisionPromptMu.RUnlock()

	baseDir, err := docxVisionPromptsBaseDir()
	if err != nil {
		return "", err
	}
	promptPath := filepath.Join(baseDir, "core", "prompts", filename)
	content, err := os.ReadFile(promptPath)
	if err != nil {
		return "", fmt.Errorf("docx vision prompt %q: %w", filename, err)
	}
	cached := strings.TrimSpace(string(content))
	docxVisionPromptMu.Lock()
	docxVisionPromptCache[filename] = cached
	docxVisionPromptMu.Unlock()
	return cached, nil
}

func docxVisionPromptsBaseDir() (string, error) {
	var initErr error
	docxVisionPromptsOnce.Do(func() {
		root := utility.GetProjectRoot()
		if _, statErr := os.Stat(filepath.Join(root, "core", "prompts")); statErr == nil {
			docxVisionPromptsBase = root
			return
		}
		initErr = fmt.Errorf("core/prompts not found under project root %q", root)
	})
	if initErr != nil {
		return "", initErr
	}
	return docxVisionPromptsBase, nil
}

func buildVisionMessages(prompt, imageBase64 string) []modelModule.Message {
	dataURI := strings.TrimSpace(imageBase64)
	if !strings.HasPrefix(dataURI, "data:image/") {
		dataURI = "data:image/png;base64," + dataURI
	}
	return []modelModule.Message{{
		Role: "user",
		Content: []interface{}{
			map[string]any{"type": "text", "text": prompt},
			map[string]any{"type": "image_url", "image_url": map[string]any{"url": dataURI}},
		},
	}}
}

func extractDOCXVisionAnswer(resp *modelModule.ChatResponse) string {
	if resp == nil || resp.Answer == nil {
		return ""
	}
	return strings.TrimSpace(*resp.Answer)
}

func defaultVisionChatInvoker(ctx context.Context,
	driver modelModule.ModelDriver,
	modelName string,
	messages []modelModule.Message,
	apiConfig *modelModule.APIConfig,
) (*modelModule.ChatResponse, error) {
	vision := true
	return driver.ChatWithMessages(ctx, modelName, messages, apiConfig, &modelModule.ChatConfig{Vision: &vision}, nil)
}
