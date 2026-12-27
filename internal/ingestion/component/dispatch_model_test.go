package component_test

import (
	"context"
	"errors"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/ingestion/component"
	"multirag/internal/ingestion/component/chunker"
)

type audioDriver struct {
	models.ModelDriver
	calls int
	text  string
	err   error
}

func (a *audioDriver) TranscribeAudio(_ context.Context, _ *string, b []byte, _ *models.APIConfig, _ *models.ASRConfig, _ *common.ModelUsage) (*models.ASRResponse, error) {
	a.calls++
	if string(b) != "payload" {
		return nil, errors.New("unexpected audio input")
	}
	return &models.ASRResponse{Text: &a.text}, a.err
}

func TestParserMediaUsesBoundTenant(t *testing.T) {
	for _, tc := range []struct {
		name, format, text string
		err                error
	}{
		{"default", "", "heard payload", nil},
		{"text", "text", "heard payload", nil},
		{"json", "json", "heard payload", nil},
		{"empty", "", " ", nil},
		{"failed", "json", "partial result", errors.New("transcription failed")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			driver := &audioDriver{text: tc.text, err: tc.err}
			calls := 0
			db := &gorm.DB{}
			ctx := component.WithMediaModelResolver(t.Context(), "owner", func(_ context.Context, selected *gorm.DB, tenantID string, kind entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
				if selected != db || tenantID != "owner" || kind != entity.ModelTypeSpeech2Text {
					t.Fatalf("unexpected binding %q %s", tenantID, kind)
				}
				calls++
				return driver, "speech", &models.APIConfig{}, nil
			})
			params := map[string]any{}
			if tc.format != "" {
				params["audio"] = map[string]any{"output_format": tc.format}
			}
			parser, err := component.NewParserComponent(params)
			if err != nil {
				t.Fatal(err)
			}
			inputs := map[string]any{"name": "sample.mp3", "binary": []byte("payload")}
			out, err := parser.Invoke(ctx, db, inputs)
			if calls != 1 || driver.calls != 1 {
				t.Fatalf("lookups=%d transcriptions=%d", calls, driver.calls)
			}
			if tc.err != nil || tc.text == " " {
				if err == nil || out != nil || (tc.err != nil && !errors.Is(err, tc.err)) {
					t.Fatalf("output %v error %v", out, err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if tc.format == "json" {
				items, ok := out["json"].([]map[string]any)
				if out["output_format"] != "json" || !ok || len(items) != 1 || items[0]["text"] != tc.text || items[0]["doc_type_kwd"] != "audio" {
					t.Fatalf("unexpected audio output %v", out)
				}
			} else if out["output_format"] != "text" || out["text"] != tc.text {
				t.Fatalf("unexpected audio output %v", out)
			}
			one, err := chunker.NewOneChunker(nil)
			if err != nil {
				t.Fatal(err)
			}
			result, err := one.Invoke(ctx, nil, out)
			chunks, ok := result["chunks"].([]map[string]any)
			if err != nil || !ok || len(chunks) != 1 || chunks[0]["text"] != tc.text {
				t.Fatalf("chunks: %v error %v", result, err)
			}
			inputs["tenant_id"] = "other"
			if _, err := parser.Invoke(ctx, db, inputs); err == nil || calls != 1 || driver.calls != 1 {
				t.Fatalf("cross-tenant model access, error %v calls %d", err, calls)
			}
		})
	}
}

type videoDescriptionDriver struct {
	models.ModelDriver
	answer string
	calls  int
}

func (v *videoDescriptionDriver) ChatWithMessages(ctx context.Context, _ string, _ []models.Message, _ *models.APIConfig, _ *models.ChatConfig, _ *common.ModelUsage) (*models.ChatResponse, error) {
	v.calls++
	return &models.ChatResponse{Answer: &v.answer}, nil
}

func TestParserVideoDescriptionOnce(t *testing.T) {
	for _, answer := range []string{"A bird lands.\nA wave recedes.", "  "} {
		driver := &videoDescriptionDriver{answer: answer}
		ctx := component.WithMediaModelResolver(t.Context(), "owner", func(_ context.Context, _ *gorm.DB, tenantID string, kind entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
			if tenantID != "owner" || kind != entity.ModelTypeImage2Text {
				t.Fatalf("unexpected binding %q %s", tenantID, kind)
			}
			return driver, "vision", &models.APIConfig{}, nil
		})
		parser, err := component.NewParserComponent(map[string]any{"video": map[string]any{"output_format": "text", "prompt": "Describe."}})
		if err != nil {
			t.Fatal(err)
		}
		out, err := parser.Invoke(ctx, nil, map[string]any{"name": "clip.mp4", "binary": []byte("sample")})
		if driver.calls != 1 {
			t.Fatalf("model called %d times", driver.calls)
		}
		if answer == "  " {
			if err == nil || out != nil {
				t.Fatalf("empty description emitted %v, error %v", out, err)
			}
		} else if err != nil || out["text"] != answer {
			t.Fatalf("description %v error %v", out, err)
		}
	}
}
