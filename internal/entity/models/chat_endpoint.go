package models

import (
	"errors"
	"net/url"
	"strings"
)

// OpenAIChatBaseURL returns the bound regional endpoint for SDK clients that
// append /chat/completions themselves. Never substitute a public endpoint for
// a missing regional selection or a driver with a different auth scheme.
func (m *ChatModel) OpenAIChatBaseURL() (string, error) {
	unavailable := errors.New("OpenAI-compatible chat endpoint is unavailable")
	if m == nil || m.APIConfig == nil {
		return "", unavailable
	}
	var urls map[string]string
	var suffix string
	switch driver := m.ModelDriver.(type) {
	case interface{ openAIChatBinding() *openAIChatDriver }:
		d := driver.openAIChatBinding()
		if d == nil || d.DummyModel == nil || d.authHeader != nil || d.provider == "volcengine" {
			return "", unavailable
		}
		urls, suffix = d.BaseURL, d.URLSuffix.Chat
	case *OpenAIAPICompatibleModel:
		if driver == nil || driver.VLLMModel == nil || driver.DummyModel == nil {
			return "", unavailable
		}
		urls, suffix = driver.BaseURL, driver.URLSuffix.Chat
	case *DeepSeekModel:
		urls, suffix = driver.BaseURL, driver.URLSuffix.Chat
	case *SiliconFlowModel:
		urls, suffix = driver.BaseURL, driver.URLSuffix.Chat
	case *AliyunModel:
		urls, suffix = driver.BaseURL, driver.URLSuffix.Chat
	case *ZhipuAIModel:
		urls, suffix = driver.BaseURL, driver.URLSuffix.Chat
	default:
		return "", unavailable
	}
	base, err := resolveModelBaseURL(urls, m.APIConfig.Region)
	if err != nil {
		return "", unavailable
	}
	endpoint, ok := strings.CutSuffix(joinModelURL(base, suffix), "/chat/completions")
	parsed, err := url.Parse(endpoint)
	if !ok || err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Hostname() == "" || parsed.User != nil || parsed.RawQuery != "" || parsed.Fragment != "" || parsed.ForceQuery {
		return "", unavailable
	}
	return endpoint, nil
}

func (d *openAIChatDriver) openAIChatBinding() *openAIChatDriver { return d }
