package component

import (
	"context"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/ingestion/component/schema"
	"testing"
)

type audioDriver struct{ models.ModelDriver }

func (audioDriver) TranscribeAudio(_ *string, b []byte, _ *models.APIConfig, _ *models.ASRConfig) (*models.ASRResponse, error) {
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
	c := &ParserComponent{Param: schema.ParserParam{}.Defaults()}
	c.Param.Setups["audio"] = schema.ParserSetup{"output_format": "text"}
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
