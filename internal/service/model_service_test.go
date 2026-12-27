package service

import (
	"testing"

	"multirag/internal/common"
)

func TestModelProviderServiceAlterModelRejectsInvalidStatus(t *testing.T) {
	svc := NewModelProviderService()
	_, code, err := svc.AlterModel(t.Context(), "OpenAI", "default", "", "owner", "stored-model", map[string]any{"status": "disabled"})
	if err == nil || code != common.CodeBadRequest {
		t.Fatalf("invalid status returned %v, %v", code, err)
	}
}

func TestModelProviderServiceAlterModelRejectsMissingModelSelector(t *testing.T) {
	svc := NewModelProviderService()
	_, code, err := svc.AlterModel(t.Context(), "OpenAI", "default", " ", "owner", "", map[string]any{"status": "active"})
	if err == nil || code != common.CodeBadRequest {
		t.Fatalf("empty selectors returned %v, %v", code, err)
	}
}
