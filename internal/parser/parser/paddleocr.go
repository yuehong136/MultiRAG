package parser

import (
	"context"
	"errors"
	"multirag/internal/common"
	"multirag/internal/entity/models"
	"regexp"
	"strings"
)

// imgTagPattern matches HTML <img> tags and <div> wrappers, mirroring
// Python's _MARKDOWN_IMAGE_PATTERN in deepdoc/parser/paddleocr_parser.py.
var imgTagPattern = regexp.MustCompile(
	`(?is)<div[^>]*>\s*<img[^>]*/>\s*</div>|<img[^>]*/>`,
)

// ParsePaddleOCRImage reuses the provider's bounded job (submit, poll,
// fetch) implementation, including its result URL validation.
func ParsePaddleOCRImage(ctx context.Context, data []byte) (string, error) {
	token := common.GetEnv(common.EnvPaddleOCRAccessToken)
	if token == "" {
		return "", errors.New("paddleocr: missing access token")
	}
	base := strings.TrimRight(common.GetEnv(common.EnvPaddleOCRBaseURL), "/")
	if base == "" {
		base = "https://paddleocr.aistudio-app.com"
	}
	algo := common.GetEnv(common.EnvPaddleOCRAlgorithm)
	if algo == "" {
		algo = "PaddleOCR-VL"
	}
	driver := models.NewPaddleOCRModel(map[string]string{"default": base}, models.URLSuffix{OCR: "/api/v2/ocr/jobs"})
	return ParseRegisteredPaddleOCRImage(ctx, data, driver, algo, &models.APIConfig{APIKey: &token, Context: ctx})
}

// ParseRegisteredPaddleOCRImage uses the caller's selected endpoint, algorithm and credentials.
func ParseRegisteredPaddleOCRImage(ctx context.Context, data []byte, driver *models.PaddleOCRModel, algo string, config *models.APIConfig) (string, error) {
	if driver == nil || algo == "" || config == nil {
		return "", errors.New("paddleocr: missing model binding")
	}
	resp, err := driver.OCRFile(ctx, &algo, data, config, &models.OCRConfig{Algorithm: algo}, nil)
	if err != nil {
		return "", err
	}
	if resp == nil || resp.Text == nil {
		return "", errors.New("paddleocr: empty response")
	}
	return strings.TrimSpace(imgTagPattern.ReplaceAllString(*resp.Text, "")), nil
}
