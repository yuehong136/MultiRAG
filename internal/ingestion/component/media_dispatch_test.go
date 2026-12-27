package component_test

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/ingestion/component"
)

type mediaPromptDriver struct {
	models.ModelDriver
	messages []models.Message
}

func (d *mediaPromptDriver) ChatWithMessages(_ context.Context, _ string, messages []models.Message, _ *models.APIConfig, _ *models.ChatConfig, _ *common.ModelUsage) (*models.ChatResponse, error) {
	d.messages = append(d.messages, messages...)
	return &models.ChatResponse{Answer: new("description")}, nil
}

func TestParserMediaPromptByFamily(t *testing.T) {
	t.Setenv(common.EnvDeepDocURL, "")
	t.Setenv(common.EnvTensorrtDLAServer, "")
	const fallback = "Describe this image in detail."
	for _, tc := range []struct {
		family, filename, system, prompt, want string
	}{
		{"image", "image.png", "describe image", "describe every frame", "describe image"},
		{"image", "image.png", "", "describe every frame", fallback},
		{"image", "image.png", "", "", fallback},
		{"video", "video.mp4", "describe image", "describe every frame", ""},
	} {
		t.Run(tc.family, func(t *testing.T) {
			driver := new(mediaPromptDriver)
			ctx := component.WithMediaModelResolver(t.Context(), "owner", func(_ context.Context, _ *gorm.DB, tenant string, kind entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
				if tenant != "owner" || kind != entity.ModelTypeImage2Text {
					t.Fatal("unexpected model binding", tenant, kind)
				}
				return driver, "vision", &models.APIConfig{}, nil
			})
			parser, err := component.NewParserComponent(map[string]any{tc.family: map[string]any{
				"output_format": "text", "parse_method": "vision", "lang": "English", "system_prompt": tc.system, "prompt": tc.prompt,
			}})
			if err != nil {
				t.Fatal(err)
			}
			input := map[string]any{"name": tc.filename, "binary": []byte("payload")}
			out, err := parser.Invoke(ctx, nil, input)
			if tc.family == "video" {
				if !errors.Is(err, models.ErrUnsupportedCapability) || len(driver.messages) != 0 || out != nil {
					t.Fatalf("unsupported video: %v %v calls=%d", out, err, len(driver.messages))
				}
				return
			}
			if err != nil || len(driver.messages) != 1 || driver.messages[0].Role != "user" {
				t.Fatal("dispatch", err, len(driver.messages), out)
			}
			items, ok := out["json"].([]map[string]any)
			if !ok || len(items) != 1 || out["output_format"] != "json" || items[0]["image"] != "data:image/png;base64,cGF5bG9hZA==" || items[0]["doc_type_kwd"] != "image" || items[0]["text"] != "description" {
				t.Fatalf("image output: %#v", out)
			}
			parts := driver.messages[0].Content.([]any)
			if len(parts) != 2 || parts[0].(map[string]any)["text"] != tc.want {
				t.Fatalf("wanted %q got %v", tc.want, parts)
			}
			key := tc.family + "_url"
			uri := parts[1].(map[string]any)[key].(map[string]any)["url"].(string)
			if !strings.HasPrefix(uri, "data:"+tc.family+"/") || !strings.HasSuffix(uri, ";base64,cGF5bG9hZA==") {
				t.Fatalf("invalid %s payload", key)
			}
			cancelled, cancel := context.WithCancel(ctx)
			cancel()
			if _, err := parser.Invoke(cancelled, nil, input); err == nil || len(driver.messages) != 1 {
				t.Fatalf("cancelled dispatch: calls=%d err=%v", len(driver.messages), err)
			}
			input["tenant_id"] = "other"
			if _, err := parser.Invoke(ctx, nil, input); err == nil || len(driver.messages) != 1 {
				t.Fatal("cross-tenant media dispatch", err)
			}
			if _, err := parser.Invoke(t.Context(), nil, input); err == nil || len(driver.messages) != 1 {
				t.Fatal("unbound media dispatch", err)
			}
		})
	}
}

func TestParserMediaRejectsUnresolvedOCR(t *testing.T) {
	t.Setenv(common.EnvDeepDocURL, "")
	t.Setenv(common.EnvTensorrtDLAServer, "")
	t.Setenv(common.EnvPaddleOCRAccessToken, "")
	driver := new(mediaPromptDriver)
	ctx := component.WithMediaModelResolver(t.Context(), "owner", func(context.Context, *gorm.DB, string, entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
		return driver, "vision", &models.APIConfig{}, nil
	})
	for _, selector := range []string{strings.Repeat("f", 32), "model:invalid"} {
		parser, err := component.NewParserComponent(map[string]any{"image": map[string]any{"output_format": "text", "parse_method": "vision", "layout_recognize": selector}})
		if err != nil {
			t.Fatal(err)
		}
		out, err := parser.Invoke(ctx, nil, map[string]any{"name": "image.png", "binary": []byte("payload")})
		if err == nil || out != nil || len(driver.messages) > 0 {
			t.Fatal("unresolved explicit OCR selector reached fallback")
		}
	}
}

func TestParserMediaPaddleFailureAndCancellation(t *testing.T) {
	t.Setenv(common.EnvDeepDocURL, "")
	t.Setenv(common.EnvTensorrtDLAServer, "")
	var calls atomic.Int32
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		http.Error(w, "provider secret", http.StatusServiceUnavailable)
	}))
	defer mock.Close()
	id := strings.Repeat("a", 32)
	driver := new(mediaPromptDriver)
	parser, err := component.NewParserComponent(map[string]any{"image": map[string]any{"output_format": "text", "parse_method": "vision", "layout_recognize": id}})
	if err != nil {
		t.Fatal(err)
	}
	input := map[string]any{"name": "image.png", "binary": []byte("payload")}
	for _, cancelled := range []bool{true, false} {
		ctx, cancel := context.WithCancel(t.Context())
		ctx = component.WithMediaModelResolver(ctx, "owner", func(context.Context, *gorm.DB, string, entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
			return driver, "vision", &models.APIConfig{}, nil
		})
		ctx = component.WithPaddleOCRResolver(ctx, func(_ context.Context, _ *gorm.DB, owner, selector string) (*models.PaddleOCRModel, string, *models.APIConfig, error) {
			if cancelled {
				cancel()
			}
			return models.NewPaddleOCRModel(map[string]string{"default": mock.URL}, models.URLSuffix{OCR: "/jobs"}), "PP-OCRv6", &models.APIConfig{APIKey: new("selected"), RegisteredModelID: selector, TenantID: owner, ProviderName: "PaddleOCR"}, nil
		})
		out, err := parser.Invoke(ctx, nil, input)
		cancel()
		if cancelled {
			if !errors.Is(err, context.Canceled) || out != nil || calls.Load() != 0 || len(driver.messages) != 0 {
				t.Fatalf("cancelled OCR: %v", err)
			}
		} else if err != nil || out == nil || calls.Load() != 1 || len(driver.messages) != 1 {
			t.Fatalf("authorized OCR failure should allow fallback: calls=%d VLM=%d err=%v", calls.Load(), len(driver.messages), err)
		}
	}
}
