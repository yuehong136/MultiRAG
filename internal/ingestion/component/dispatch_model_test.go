package component

import (
	"context"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/ingestion/component/schema"
	"testing"

	"multirag/internal/common"
)

type audioDriver struct{ models.ModelDriver }

func (audioDriver) TranscribeAudio(ctx context.Context, _ *string, b []byte, _ *models.APIConfig, _ *models.ASRConfig, _ *common.ModelUsage) (*models.ASRResponse, error) {
	s := "heard " + string(b)
	return &models.ASRResponse{Text: &s}, nil
}
func TestParserMediaUsesBoundTenant(t *testing.T) {
	calls := 0
	ctx := WithMediaModelResolver(t.Context(), "owner", func(_ context.Context, tenantID string, kind entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
		if tenantID != "owner" || kind != entity.ModelTypeSpeech2Text {
			t.Fatalf("unexpected binding %q %s", tenantID, kind)
		}
		calls++
		return audioDriver{}, "speech", &models.APIConfig{}, nil
	})
	c := &ParserComponent{Param: schema.ParserParam{}.Defaults(), Setups: defaultSetups()}
	c.Setups["audio"] = schema.ParserSetup{"output_format": "text"}
	inputs := map[string]any{"name": "sample.mp3", "binary": []byte("payload")}
	out, err := c.Invoke(ctx, inputs)
	if err != nil || out["text"] != "heard payload" {
		t.Fatalf("output %v error %v", out, err)
	}
	inputs["tenant_id"] = "other"
	if _, err := c.Invoke(ctx, inputs); err == nil || calls != 1 {
		t.Fatalf("cross-tenant model access, error %v calls %d", err, calls)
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
		ctx := WithMediaModelResolver(t.Context(), "owner", func(_ context.Context, tenantID string, kind entity.ModelType) (models.ModelDriver, string, *models.APIConfig, error) {
			if tenantID != "owner" || kind != entity.ModelTypeImage2Text {
				t.Fatalf("unexpected binding %q %s", tenantID, kind)
			}
			return driver, "vision", &models.APIConfig{}, nil
		})
		parser := &ParserComponent{Param: schema.ParserParam{}.Defaults(), Setups: defaultSetups()}
		parser.Setups["video"] = schema.ParserSetup{"output_format": "text", "prompt": "Describe."}
		out, err := parser.Invoke(ctx, map[string]any{"name": "clip.mp4", "binary": []byte("sample")})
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
