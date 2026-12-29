// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0.
package models

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"

	"multirag/internal/common"
)

const (
	sparkModel = "spark-x2.5-1.7b"
	sparkMaaS  = "https://maas-api.cn-huabei-1.xf-yun.com"
	sparkXHost = "https://spark-api-open.xf-yun.com"
)

type XunFeiModel struct{ *openAIChatDriver }

func NewXunFeiModel(urls map[string]string, suffix URLSuffix) *XunFeiModel {
	d := newOpenAIChatDriver(urls, suffix, "XunFei Spark", xunFeiChatBody)
	d.parser = OpenAIParserConfig
	d.waitForStreamEOF = true
	d.strictDiscovery = true
	d.rejectNonzeroCode = true
	return &XunFeiModel{d}
}

func xunFeiChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	switch name {
	case "Spark-Max", "Spark-Max-32K", "Spark-Pro", "Spark-Pro-128K", "Spark-Lite", "Spark-4.0-Ultra":
		return nil, fmt.Errorf("xunfei: select the current model ID and update the endpoint and credentials")
	}

	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if strings.HasPrefix(name, "spark-x2.") {
		if limit, ok := body["max_tokens"]; ok {
			body["max_completion_tokens"] = limit
			delete(body, "max_tokens")
		}
	}
	if config != nil && config.Thinking != nil {
		kind := "disabled"
		if *config.Thinking {
			kind = "enabled"
		}
		body["thinking"] = map[string]any{"type": kind}
	}
	return body, nil
}

func sparkAPIConfig(api *APIConfig) (*APIConfig, error) {
	if api == nil || api.APIKey == nil || strings.TrimSpace(*api.APIKey) == "" {
		return nil, fmt.Errorf("xunfei: API key is required")
	}
	key := strings.TrimSpace(*api.APIKey)
	if strings.HasPrefix(key, "[") {
		return nil, fmt.Errorf("xunfei: enter a single API key")
	}
	if strings.HasPrefix(key, "{") {
		// The speech product requires separate AppID, APIKey and APISecret.
		// Only a complete combined speech/chat binding has a password field.
		var bundle struct {
			AppID    string `json:"spark_app_id"`
			Key      string `json:"spark_api_key"`
			Secret   string `json:"spark_api_secret"`
			Password string `json:"spark_api_password"`
		}
		if json.Unmarshal([]byte(key), &bundle) != nil || strings.TrimSpace(bundle.AppID) == "" || strings.TrimSpace(bundle.Key) == "" || strings.TrimSpace(bundle.Secret) == "" || strings.TrimSpace(bundle.Password) == "" {
			return nil, fmt.Errorf("xunfei: update the API key or supply complete speech credentials")
		}

		key = strings.TrimSpace(bundle.Password)
	}
	local := *api
	local.APIKey = &key
	return &local, nil
}

// The independent X1.5 and X2 APIs share the ID spark-x. Never redirect an
// account to a different authority or rewrite a self-hosted model ID.
func (x *XunFeiModel) driverForModel(name string, messages []Message, api *APIConfig, config *ChatConfig) (*openAIChatDriver, error) {
	base, err := resolveModelBaseURL(x.BaseURL, api.Region)
	if err != nil {
		return nil, err
	}
	if strings.TrimSuffix(strings.TrimRight(base, "/"), "/v2") == sparkMaaS && !strings.HasPrefix(name, "spark-x2.") {
		return nil, fmt.Errorf("xunfei: select a MaaS model or bind the instance to its own endpoint")
	}
	if name != "spark-x" || base != sparkXHost || strings.Trim(x.URLSuffix.Chat, "/") != "v2/chat/completions" {
		return x.openAIChatDriver, nil
	}
	toolTurn := config != nil && len(boundToolNames(config.Tools)) > 0
	for i := len(messages) - 1; !toolTurn && i >= 0; i-- {
		if messages[i].Role == "user" {
			break
		}
		toolTurn = messages[i].Role == "tool"
	}
	if !toolTurn {
		return x.openAIChatDriver, nil
	}
	d := *x.openAIChatDriver
	model := *x.DummyModel
	model.URLSuffix.Chat = "x2/chat/completions"
	d.DummyModel = &model
	return &d, nil
}

func (x *XunFeiModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	api = api.withContext(ctx)

	local, err := sparkAPIConfig(api)
	if err != nil {
		return nil, err
	}
	d, err := x.driverForModel(name, messages, local, config)
	if err != nil {
		return nil, err
	}
	return d.ChatWithMessages(ctx, name, messages, local, config, modelUsage)
}

func (x *XunFeiModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, send func(*string, *string) error) error {
	api = api.withContext(ctx)

	local, err := sparkAPIConfig(api)
	if err != nil {
		return err
	}
	d, err := x.driverForModel(name, messages, local, config)
	if err != nil {
		return err
	}
	return d.ChatStreamlyWithSender(ctx, name, messages, local, config, modelUsage, send)
}

// Spark exposes no models endpoint in this catalog. This is local discovery,
// not credential verification; CheckConnection performs an authenticated call.
func (x *XunFeiModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	api = api.withContext(ctx)

	if err := requestContext(api).Err(); err != nil {
		return nil, err
	}
	// The hosted Spark catalog has no discovery route. A configured
	// gateway inventory uses the same resolved key as its chat calls.
	if x.URLSuffix.Models != "" {
		local, err := sparkAPIConfig(api)
		if err != nil {
			return nil, err
		}
		return x.openAIChatDriver.ListModels(ctx, local)
	}
	names := []string{sparkModel}
	if api != nil && api.Catalog != nil {
		if provider := api.Catalog.FindProvider(x.Name()); provider != nil {
			names = nil
			for _, model := range provider.Models {
				if model != nil && model.Name != "" {
					names = append(names, model.Name)
				}
			}
		}
	}
	return ParseListModel(api, x.Name(), names, nil)
}

func (x *XunFeiModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	name := sparkModel
	if api != nil && api.ModelName != "" {
		name = api.ModelName
	}
	limit := 1
	_, err := x.ChatWithMessages(ctx, name, []Message{{Role: "user", Content: "Hi"}}, api, &ChatConfig{MaxTokens: &limit}, nil)
	return err
}

var _ ModelDriver = (*XunFeiModel)(nil)
