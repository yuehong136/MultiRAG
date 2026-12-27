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

var sparkModelVersions = map[string]string{
	"Spark-Max":       "generalv3.5",
	"Spark-Max-32K":   "max-32k",
	"Spark-Lite":      "lite",
	"Spark-Pro":       "generalv3",
	"Spark-Pro-128K":  "pro-128k",
	"Spark-4.0-Ultra": "4.0Ultra",
}

type XunFeiModel struct{ *openAIChatDriver }

func NewXunFeiModel(urls map[string]string, suffix URLSuffix) *XunFeiModel {
	d := newOpenAIChatDriver(urls, suffix, "XunFei Spark", xunFeiChatBody)
	d.waitForStreamEOF = true
	d.rejectNonzeroCode = true
	return &XunFeiModel{d}
}

func xunFeiChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	if version, ok := sparkModelVersions[name]; ok {
		name = version
	}
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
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
	if strings.HasPrefix(key, "{") {
		var bundle struct {
			Password *string `json:"spark_api_password"`
		}
		if err := json.Unmarshal([]byte(key), &bundle); err != nil || bundle.Password == nil || strings.TrimSpace(*bundle.Password) == "" {
			return nil, fmt.Errorf("xunfei: credential bundle requires spark_api_password")
		}
		key = strings.TrimSpace(*bundle.Password)
	}
	local := *api
	local.APIKey = &key
	return &local, nil
}

// X1.5 and X2 share the spark-x model ID. Only the default official
// endpoint selects X2 for tools. Keep custom routes and legacy versions intact.
func (x *XunFeiModel) driverForModel(name string, messages []Message, api *APIConfig, config *ChatConfig) *openAIChatDriver {
	legacy := false
	for alias, version := range sparkModelVersions {
		if name == alias || name == version {
			legacy = true
			break
		}
	}
	if strings.Trim(x.URLSuffix.Chat, "/") != "v2/chat/completions" {
		return x.openAIChatDriver
	}
	endpoint := "v1/chat/completions"
	if !legacy {
		if name != "spark-x" {
			return x.openAIChatDriver
		}
		base, err := resolveModelBaseURL(x.BaseURL, api.Region)
		if err != nil || base != "https://spark-api-open.xf-yun.com" {
			return x.openAIChatDriver
		}
		toolTurn := config != nil && len(boundToolNames(config.Tools)) > 0
		for i := len(messages) - 1; !toolTurn && i >= 0; i-- {
			if messages[i].Role == "user" {
				break
			}
			toolTurn = messages[i].Role == "tool"
		}
		if !toolTurn {
			return x.openAIChatDriver
		}
		endpoint = "x2/chat/completions"
	}
	d := *x.openAIChatDriver
	model := *x.DummyModel
	model.URLSuffix.Chat = endpoint
	d.DummyModel = &model
	return &d
}

func (x *XunFeiModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	api = api.withContext(ctx)

	local, err := sparkAPIConfig(api)
	if err != nil {
		return nil, err
	}
	return x.driverForModel(name, messages, local, config).ChatWithMessages(ctx, name, messages, local, config, modelUsage)
}

func (x *XunFeiModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, send func(*string, *string) error) error {
	api = api.withContext(ctx)

	local, err := sparkAPIConfig(api)
	if err != nil {
		return err
	}
	return x.driverForModel(name, messages, local, config).ChatStreamlyWithSender(ctx, name, messages, local, config, modelUsage, send)
}

// Spark exposes no models endpoint in this catalog. This is local discovery,
// not credential verification; CheckConnection performs an authenticated call.
func (x *XunFeiModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	api = api.withContext(ctx)

	if err := requestContext(api).Err(); err != nil {
		return nil, err
	}
	return ParseListModel(api, x.Name(), []string{"spark-x"}, nil)
}

func (x *XunFeiModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	limit := 1
	_, err := x.ChatWithMessages(ctx, "Spark-Lite", []Message{{Role: "user", Content: "Hi"}}, api, &ChatConfig{MaxTokens: &limit}, nil)
	return err
}

var _ ModelDriver = (*XunFeiModel)(nil)
