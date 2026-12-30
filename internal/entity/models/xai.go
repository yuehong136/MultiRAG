// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
package models

import (
	"context"
	"fmt"
	"strings"
)

type XAIModel struct{ *openAIChatDriver }

func NewXAIModel(baseURL map[string]string, suffix URLSuffix) *XAIModel {
	suffix.Models = strings.Trim(suffix.Models, "/")
	d := newOpenAIChatDriver(baseURL, suffix, "xai", xaiBody)
	d.parser = OpenAIParserConfig
	d.strictDiscovery = true

	return &XAIModel{d}
}

func xaiBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := aliyunChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	delete(body, "enable_thinking")

	return body, nil
}

func (x *XAIModel) CheckConnection(ctx context.Context, config *APIConfig) error {
	config = config.withContext(ctx)

	names, err := x.ListModels(ctx, config)
	if err != nil {
		return err
	}
	if len(names) == 0 {
		return fmt.Errorf("xai: model list is empty")
	}
	return nil
}
