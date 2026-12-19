//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package service

import (
	"context"
	"errors"
	"strings"

	"multirag/internal/entity/models"
)

// Chat binds the authorized model, including numeric tenant bindings, before
// applying the model's own defaults and checking the provider response.
func (s *SearchbotService) Chat(ctx context.Context, tenantID string, selector any, messages []models.Message, config map[string]interface{}) (string, error) {
	model, err := s.bindModel(ctx, tenantID, selector)
	if err != nil {
		return "", err
	}
	if model == nil || model.ModelDriver == nil || model.ModelName == nil {
		return "", errors.New("chat model unavailable")
	}
	local, api := *model, models.APIConfig{}
	if model.APIConfig != nil {
		api = *model.APIConfig
	}
	api.Context, local.APIConfig = ctx, &api
	response, err := local.ChatWithMessages(messages, config)
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(ExtractVisibleAnswer(*response.Answer)), nil
}

// chatStreamWithContext keeps backpressure and reports transport and sender
// failures to the session owner before it commits the result.
func chatStreamWithContext(ctx context.Context, model *models.ChatModel, messages []models.Message, config map[string]interface{}, send func(*string, *string) error) error {
	local, api := *model, models.APIConfig{}
	if model.APIConfig != nil {
		api = *model.APIConfig
	}
	api.Context, local.APIConfig = ctx, &api
	return local.ChatStreamlyWithSender(messages, config, send)
}
