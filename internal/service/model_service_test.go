package service

import (
	"testing"

	"multirag/internal/common"
)

func TestModelProviderServiceUpdateModelStatusRejectsInvalidStatus(t *testing.T) {
	svc := NewModelProviderService()
	code, err := svc.UpdateModelStatus("OpenAI", "default", "", "owner", "stored-model", "disabled")
	if err == nil || code != common.CodeBadRequest {
		t.Fatalf("invalid status returned %v, %v", code, err)
	}
}

func TestModelProviderServiceUpdateModelStatusRejectsMissingModelSelector(t *testing.T) {
	svc := NewModelProviderService()
	code, err := svc.UpdateModelStatus("OpenAI", "default", " ", "owner", "", "active")
	if err == nil || code != common.CodeBadRequest {
		t.Fatalf("empty selectors returned %v, %v", code, err)
	}
}
