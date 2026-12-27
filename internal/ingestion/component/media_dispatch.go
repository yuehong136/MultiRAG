//
// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.
//

// Media dispatch: image, audio, video parser branches that require
// model access (OCR, IMAGE2TEXT, SPEECH2TEXT) at the component
// layer. Mirrors Python's _image / _audio / _video methods in
// rag/flow/parser/parser.py and rag/app/picture.py.
//
// These follow the maybeDispatchPDFVision pattern: they bypass
// dispatchParse and call the model directly from the component
// layer, returning a parserDispatchResult.

package component

import (
	"bytes"
	"context"
	"encoding/base64"
	"fmt"
	"image"
	// Import image decoders for common formats.
	_ "image/gif"
	_ "image/jpeg"
	_ "image/png"

	"sort"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/common"
	inference "multirag/internal/deepdoc/parser/pdf/inference"
	"multirag/internal/entity"
	modelModule "multirag/internal/entity/models"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/parser/parser"
	"multirag/internal/utility"
)

// No registered Go vision driver currently accepts a video payload. Never
// request a description from a prompt whose accompanying media was discarded.
func maybeDispatchVideo(ctx context.Context, fileType utility.FileType, binary []byte, setups map[string]schema.ParserSetup) (parserDispatchResult, bool, error) {
	if fileType != utility.FileTypeVIDEO || setups["video"] == nil {
		return parserDispatchResult{}, false, nil
	}
	if err := ctx.Err(); err != nil {
		return parserDispatchResult{}, true, err
	}
	if err := modelModule.ValidateMediaBytes(binary); err != nil {
		return parserDispatchResult{}, true, err
	}
	return parserDispatchResult{}, true, fmt.Errorf("Parser: video parsing: %w", modelModule.ErrUnsupportedCapability)
}

type paddleOCRResolver func(context.Context, *gorm.DB, string, string) (*modelModule.PaddleOCRModel, string, *modelModule.APIConfig, error)
type paddleOCRResolverKey struct{}

// WithPaddleOCRResolver attaches the task's tenant-aware OCR model lookup.
func WithPaddleOCRResolver(ctx context.Context, resolve paddleOCRResolver) context.Context {
	return context.WithValue(ctx, paddleOCRResolverKey{}, resolve)
}

// Image dispatch: OCR + IMAGE2TEXT vision describe ---
// Mirrors Python's rag/app/picture.py:chunk() image branch:
//   1. Try a registered PaddleOCR model or a legacy @PaddleOCR setting
//   2. Fallback to local ONNX OCR (DeepDoc /predict/ocr endpoint)
//   3. If OCR text is short (≤32 chars or ≤32 English words),
//      also call IMAGE2TEXT VLM describe()
//   4. Returns combined text

func maybeDispatchImage(ctx context.Context, db *gorm.DB,
	fileType utility.FileType,
	filename string,
	binary []byte,
	inputs map[string]any,
	setups map[string]schema.ParserSetup,
) (parserDispatchResult, bool, error) {
	if fileType != utility.FileTypeVISUAL {
		return parserDispatchResult{}, false, nil
	}
	if err := ctx.Err(); err != nil {
		return parserDispatchResult{}, true, err
	}
	if err := modelModule.ValidateMediaBytes(binary); err != nil {
		return parserDispatchResult{}, true, err
	}
	setup, ok := setups["image"]
	if !ok {
		return parserDispatchResult{}, false, nil
	}
	tenantID := mediaTenantID(ctx, inputs)
	if tenantID == "" {
		return parserDispatchResult{}, true,
			fmt.Errorf("Parser: image requires tenant_id")
	}

	// --- Phase 1: OCR ---
	var ocrText string

	// An explicit registration must never resolve to the server's default
	// credentials. Only an authorized model's OCR failure may fall back.
	selector := strings.TrimSpace(getStringOr(setup, "layout_recognize", ""))
	id, prefixed := strings.CutPrefix(selector, "model:")
	if prefixed || modelModule.IsRegisteredModelID(id) {
		owner, _ := ctx.Value(mediaTenantKey{}).(string)
		resolve, _ := ctx.Value(paddleOCRResolverKey{}).(paddleOCRResolver)
		if owner != tenantID || resolve == nil || !modelModule.IsRegisteredModelID(id) {
			return parserDispatchResult{}, true, fmt.Errorf("Parser: invalid image OCR binding")
		}
		driver, name, api, err := resolve(ctx, db, owner, id)
		if err != nil || driver == nil || name == "" || api == nil || api.RegisteredModelID != id || api.TenantID != owner || api.ProviderName != "PaddleOCR" {
			if ctx.Err() != nil {
				return parserDispatchResult{}, true, ctx.Err()
			}
			return parserDispatchResult{}, true, fmt.Errorf("Parser: registered PaddleOCR model unavailable")
		}
		ocrText, _ = parser.ParseRegisteredPaddleOCRImage(ctx, binary, driver, name, api)
	} else if recognizer, _ := normalizeLayoutRecognizer(selector); strings.EqualFold(recognizer, "PaddleOCR") {
		ocrText, _ = parser.ParsePaddleOCRImage(ctx, binary)
	}
	if err := ctx.Err(); err != nil {
		return parserDispatchResult{}, true, err
	}

	// Step 1b: Fallback to local ONNX OCR (DeepDoc /predict/ocr).
	// Mirrors Python's picture.py:ocr(np.array(img)) from deepdoc.vision.
	if ocrText == "" {
		if txt, err := runLocalImageOCR(ctx, binary); err == nil && txt != "" {
			ocrText = txt
		}
	}

	dataURI := "data:" + imageMIME(filename) + ";base64," + base64.StdEncoding.EncodeToString(binary)
	imageResult := func(text string) parserDispatchResult {
		return parserDispatchResult{OutputFormat: "json", DocType: "image", Text: text, JSON: []map[string]any{{"text": text, "doc_type_kwd": "image", "image": dataURI}}}
	}

	// --- Phase 2: VLM description (when OCR text is short) ---
	// Mirrors Python's check: if (eng and len(txt.split()) > 32) or len(txt) > 32
	// then use OCR text only; otherwise call cv_mdl.describe().
	lang := getStringOr(setup, "lang", "")
	eng := strings.EqualFold(lang, "english")

	if ocrText != "" {
		wordCount := len(strings.Fields(ocrText))
		charCount := len(ocrText)
		if (eng && wordCount > 32) || charCount > 32 {
			// OCR returned substantial text — skip VLM.
			return imageResult(ocrText), true, nil
		}
	}

	// Short OCR text (or no text): supplement with VLM describe.
	driver, modelName, apiConfig, err := resolveTenantModelByType(ctx, db, tenantID, entity.ModelTypeImage2Text)
	if err != nil {
		// If VLM is unavailable but we have OCR text, return it.
		if ocrText != "" {
			return imageResult(ocrText), true, nil
		}
		return parserDispatchResult{}, true,
			fmt.Errorf("Parser: picture image2text model: %w", err)
	}

	prompt := "Describe this image in detail."
	if v, ok := setup["system_prompt"].(string); ok && v != "" {
		prompt = v
	}
	messages := []modelModule.Message{{
		Role: "user",
		Content: []interface{}{
			map[string]any{"type": "text", "text": prompt},
			map[string]any{"type": "image_url", "image_url": map[string]any{"url": dataURI}},
		},
	}}
	if err := ctx.Err(); err != nil {
		return parserDispatchResult{}, true, err
	}
	vision := true
	resp, err := driver.ChatWithMessages(ctx, modelName, messages, apiConfig, &modelModule.ChatConfig{Vision: &vision}, nil)
	if err != nil {
		if ocrText != "" {
			return imageResult(ocrText), true, nil
		}
		return parserDispatchResult{}, true,
			fmt.Errorf("Parser: picture describe: %w", err)
	}
	vlmText := ""
	if resp != nil && resp.Answer != nil {
		vlmText = strings.TrimSpace(*resp.Answer)
	}

	// Combine OCR + VLM text.
	// Mirrors Python: txt += "\n" + ans
	combined := ocrText
	if vlmText != "" {
		if combined != "" {
			combined += "\n" + vlmText
		} else {
			combined = vlmText
		}
	}
	return imageResult(combined), true, nil
}

// Audio dispatch: SPEECH2TEXT transcription ---
// Mirrors Python's rag/app/audio.py:chunk():
//   - Passes bounded bytes to the ASR driver
//   - Calls the tenant's SPEECH2TEXT model via TranscribeAudio()
//   - Returns the transcription as text

func maybeDispatchAudio(ctx context.Context, db *gorm.DB,
	fileType utility.FileType,
	filename string,
	binary []byte,
	inputs map[string]any,
	setups map[string]schema.ParserSetup,
) (parserDispatchResult, bool, error) {
	if fileType != utility.FileTypeAURAL {
		return parserDispatchResult{}, false, nil
	}
	setup, ok := setups["audio"]
	if !ok {
		return parserDispatchResult{}, false, nil
	}
	tenantID := mediaTenantID(ctx, inputs)
	if tenantID == "" {
		return parserDispatchResult{}, true,
			fmt.Errorf("Parser: audio requires tenant_id")
	}

	driver, modelName, apiConfig, err := resolveTenantModelByType(ctx, db, tenantID, entity.ModelTypeSpeech2Text)
	if err != nil {
		return parserDispatchResult{}, true,
			fmt.Errorf("Parser: audio speech2text model: %w", err)
	}

	asr, ok := driver.(modelModule.ASRDriver)
	if !ok {
		return parserDispatchResult{}, true, modelModule.ErrUnsupportedCapability
	}
	if err := modelModule.ValidateMediaBytes(binary); err != nil {
		return parserDispatchResult{}, true, err
	}
	resp, err := asr.TranscribeAudio(ctx, &modelName, binary, apiConfig, nil, nil)
	if err != nil {
		return parserDispatchResult{}, true,
			fmt.Errorf("Parser: audio transcription: %w", err)
	}

	transcription := ""
	if resp != nil && resp.Text != nil {
		transcription = *resp.Text
	}

	outputFormat, _ := setup["output_format"].(string)
	if outputFormat == "" {
		outputFormat = "json"
	}
	return parserDispatchResult{
		OutputFormat: outputFormat,
		DocType:      "audio",
		Text:         transcription,
	}, true, nil
}

// normalizeLayoutRecognizer parses layout_recognize strings like
// "model@PaddleOCR" → ("PaddleOCR", "model@PaddleOCR").
// Mirrors Python's common/parser_config_utils.py:normalize_layout_recognizer().
func normalizeLayoutRecognizer(raw string) (recognizer, modelName string) {
	lowered := strings.ToLower(raw)
	if strings.HasSuffix(lowered, "@paddleocr") {
		return "PaddleOCR", raw
	}
	if strings.HasSuffix(lowered, "@mineru") {
		return "MinerU", raw
	}
	if strings.HasSuffix(lowered, "@somark") {
		return "SoMark", raw
	}
	if strings.HasSuffix(lowered, "@opendataloader") {
		return "OpenDataLoader", raw
	}
	return raw, ""
}

// imageMIME maps common image filename extensions to MIME types
// for constructing base64 data URIs.
func imageMIME(filename string) string {
	dot := strings.LastIndex(filename, ".")
	if dot == -1 {
		return "image/png"
	}
	switch strings.ToLower(filename[dot+1:]) {
	case "jpg", "jpeg":
		return "image/jpeg"
	case "png":
		return "image/png"
	case "gif":
		return "image/gif"
	case "bmp":
		return "image/bmp"
	case "webp":
		return "image/webp"
	case "svg":
		return "image/svg+xml"
	case "tiff", "tif":
		return "image/tiff"
	case "ico":
		return "image/x-icon"
	case "avif":
		return "image/avif"
	case "heic":
		return "image/heic"
	default:
		return "image/png"
	}
}

// --- OCR helpers for picture dispatch ---

// runLocalImageOCR uses the DeepDoc inference service (/predict/ocr) to
// detect and recognize text in an image. Mirrors Python's
// deepdoc.vision.OCR (local ONNX pipeline), but routed through the
// DeepDoc HTTP service which wraps the same ONNX models.
//
// Pipeline:
//  1. Decode image bytes → image.Image
//  2. OCRDetect → find text region boxes
//  3. For each box: crop → OCRRecognize → text
//  4. Sort boxes by Y, then X (reading order)
//  5. Join all recognized text with newlines
func runLocalImageOCR(ctx context.Context, binary []byte) (string, error) {
	deepdocURL := common.GetEnv(common.EnvDeepDocURL)
	if deepdocURL == "" {
		deepdocURL = common.GetEnv(common.EnvTensorrtDLAServer)
	}
	if deepdocURL == "" {
		return "", fmt.Errorf("local OCR: DEEPDOC_URL not configured")
	}

	client, err := inference.NewClient(deepdocURL)
	if err != nil {
		return "", fmt.Errorf("local OCR: %w", err)
	}

	img, _, err := image.Decode(bytes.NewReader(binary))
	if err != nil {
		return "", fmt.Errorf("local OCR: decode image: %w", err)
	}

	// Step 1: Detect text regions.

	boxes, err := client.OCRDetect(ctx, img)
	if err != nil {
		return "", fmt.Errorf("local OCR: detect: %w", err)
	}
	if len(boxes) == 0 {
		return "", nil
	}

	// Step 2: Sort boxes by Y (top to bottom), then X (left to right)
	// for reading-order text assembly.
	sort.Slice(boxes, func(i, j int) bool {
		yi := (boxes[i].Y0 + boxes[i].Y2) / 2
		yj := (boxes[j].Y0 + boxes[j].Y2) / 2
		if yi < yj {
			return true
		}
		if yi > yj {
			return false
		}
		return boxes[i].X0 < boxes[j].X0
	})

	// Step 3: Recognize text per box.
	var texts []string
	bounds := img.Bounds()
	for _, box := range boxes {
		// Convert quad box to axis-aligned crop rect.
		x0 := int(min4(box.X0, box.X1, box.X2, box.X3))
		y0 := int(min4(box.Y0, box.Y1, box.Y2, box.Y3))
		x1 := int(max4(box.X0, box.X1, box.X2, box.X3))
		y1 := int(max4(box.Y0, box.Y1, box.Y2, box.Y3))

		// Clamp to image bounds.
		if x0 < bounds.Min.X {
			x0 = bounds.Min.X
		}
		if y0 < bounds.Min.Y {
			y0 = bounds.Min.Y
		}
		if x1 > bounds.Max.X {
			x1 = bounds.Max.X
		}
		if y1 > bounds.Max.Y {
			y1 = bounds.Max.Y
		}
		if x1 <= x0 || y1 <= y0 {
			continue
		}

		// Crop the region. This requires an image type that supports
		// cropping; for simplicity we recode through a sub-image.
		crop := cropImage(img, x0, y0, x1, y1)
		if crop == nil {
			continue
		}

		recTexts, err := client.OCRRecognize(ctx, crop)
		if err != nil {
			continue // skip boxes that fail recognition
		}
		for _, t := range recTexts {
			s := strings.TrimSpace(t.Text)
			if s != "" {
				texts = append(texts, s)
			}
		}
	}

	if len(texts) == 0 {
		return "", nil
	}
	return strings.Join(texts, "\n"), nil
}

// cropImage extracts a sub-rectangle from img. Works with any image.Image
// by converting to RGBA if needed, then cropping.
func cropImage(img image.Image, x0, y0, x1, y1 int) image.Image {
	bounds := img.Bounds()
	cropRect := image.Rect(
		bounds.Min.X+x0, bounds.Min.Y+y0,
		bounds.Min.X+x1, bounds.Min.Y+y1,
	)
	switch src := img.(type) {
	case *image.RGBA:
		return src.SubImage(cropRect)
	case *image.NRGBA:
		return src.SubImage(cropRect)
	case *image.RGBA64:
		return src.SubImage(cropRect)
	case *image.NRGBA64:
		return src.SubImage(cropRect)
	case *image.Gray:
		return src.SubImage(cropRect)
	case *image.Gray16:
		return src.SubImage(cropRect)
	case *image.YCbCr:
		return src.SubImage(cropRect)
	case *image.Paletted:
		return src.SubImage(cropRect)
	default:
		// Convert to RGBA for cropping.
		rgba := image.NewRGBA(cropRect)
		for y := cropRect.Min.Y; y < cropRect.Max.Y; y++ {
			for x := cropRect.Min.X; x < cropRect.Max.X; x++ {
				rgba.Set(x, y, img.At(x, y))
			}
		}
		return rgba
	}
}

func min4(a, b, c, d float64) float64 {
	m := a
	if b < m {
		m = b
	}
	if c < m {
		m = c
	}
	if d < m {
		m = d
	}
	return m
}

func max4(a, b, c, d float64) float64 {
	m := a
	if b > m {
		m = b
	}
	if c > m {
		m = c
	}
	if d > m {
		m = d
	}
	return m
}
