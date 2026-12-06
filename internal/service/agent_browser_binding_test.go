package service

import (
	"testing"

	"multirag/internal/entity/models"
)

func TestAgentBrowserUsesBoundChatEndpoint(t *testing.T) {
	name, key, region := "fixture", "fixture-key", "eu"
	driver := models.NewOpenAIModel(map[string]string{"default": "https://default.invalid", "eu": "https://regional.invalid/"}, models.URLSuffix{Chat: "v1/chat/completions"})
	bound := models.NewChatModel(driver, &name, &models.APIConfig{APIKey: &key, Region: &region})
	got, err := browserModelFromBinding("tenant", bound)
	if err != nil || got.TenantID != "tenant" || got.ModelName != name || got.APIKey != key || got.BaseURL != "https://regional.invalid/v1" {
		t.Fatal("incorrect tenant binding or selected endpoint", err)
	}
	region = "missing"
	if _, err := browserModelFromBinding("tenant", bound); err == nil {
		t.Fatal("missing region accepted")
	}
	bound.ModelDriver = models.NewDummyModel(nil, models.URLSuffix{})
	if _, err := browserModelFromBinding("tenant", bound); err == nil {
		t.Fatal("unsupported driver accepted")
	}
}
