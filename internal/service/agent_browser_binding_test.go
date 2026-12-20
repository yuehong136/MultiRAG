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

func TestAgentBrowserCompatibleModelBinding(t *testing.T) {
	name, key := "org/repo", "test-only"
	suffix := models.URLSuffix{Chat: "/chat/completions"}
	urls := map[string]string{"default": "https://fixture.invalid/api/v1/"}
	for _, driver := range []models.ModelDriver{
		models.NewDeepSeekModel(urls, suffix),
		models.NewCometAPIModel(urls, suffix),
		models.NewAliyunModel(urls, suffix),
		models.NewZhipuAIModel(urls, suffix),
	} {
		bound := models.NewChatModel(driver, &name, &models.APIConfig{APIKey: &key})
		got, err := browserModelFromBinding("tenant", bound)
		if err != nil || got.TenantID != "tenant" || got.APIKey != key || got.ModelName != name || got.BaseURL != "https://fixture.invalid/api/v1" {
			t.Fatalf("wrong SDK binding for %T: %v", driver, err)
		}
		if _, err = browserModelFromBinding("", bound); err == nil {
			t.Fatal("missing tenant accepted")
		}
	}
	for _, endpoint := range []string{"https://user:key@fixture.invalid", "https://fixture.invalid?token=private", "invalid", "file:///path", "https://fixture.invalid/#fragment"} {
		driver := models.NewOpenAIModel(map[string]string{"default": endpoint}, suffix)
		if _, err := browserModelFromBinding("tenant", models.NewChatModel(driver, &name, &models.APIConfig{APIKey: &key})); err == nil {
			t.Fatal("malformed model endpoint accepted")
		}
	}
	driver := models.NewOpenAIModel(urls, models.URLSuffix{Chat: "/messages"})
	if _, err := browserModelFromBinding("tenant", models.NewChatModel(driver, &name, &models.APIConfig{APIKey: &key})); err == nil {
		t.Fatal("non-chat endpoint accepted")
	}
}
