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

	"multirag/internal/dao"
	"multirag/internal/entity"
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
	response, err := local.ChatWithMessages(ctx, messages, config, nil)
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
	if send == nil {
		return errors.New("chat sender is required")
	}
	// The bound model validates the driver terminator and records usage on
	// success. This layer reports completion by returning, never as text.
	return local.ChatStreamlyWithSender(ctx, messages, config, nil, func(content, reasoning *string) error {
		if content != nil && *content == "[DONE]" {
			return nil
		}
		return send(content, reasoning)
	})
}

// StreamMindMap may replace a deleted saved ID with the owner's default before
// generation. Never retry a stream, even if it failed before the first token.
func (s *SearchbotService) StreamMindMap(ctx context.Context, tenantID string, selector any, messages []models.Message, send func(string) error) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	model, err := s.bindModel(ctx, tenantID, selector)
	if errors.Is(err, errSearchbotBindingMissing) && ctx.Err() == nil && dao.DB != nil {
		// A scoped miss can also mean an inactive, foreign or incompatible
		// binding. Check existence only, without loading another tenant's data.
		ref, parseErr := searchbotSelector(selector)
		if parseErr == nil && validModelReference(ref) {
			var count int64
			db := dao.DB.WithContext(ctx)
			if models.IsRegisteredModelID(ref) {
				db = db.Model(&entity.TenantModel{}).Where("id = ?", ref)
			} else {
				id, _ := legacyBindingID(ref)
				db = db.Model(&entity.TenantLLM{}).Where("id = ?", id)
			}
			if lookupErr := db.Count(&count).Error; lookupErr != nil {
				return lookupErr
			}
			if count == 0 && ctx.Err() == nil {
				model, err = s.bindModel(ctx, tenantID, nil)
			}
		}
	}
	if err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if model == nil || model.ModelDriver == nil || model.ModelName == nil {
		return errors.New("chat model unavailable")
	}
	return chatStreamWithContext(ctx, model, messages, map[string]interface{}{"thinking": false}, func(content, _ *string) error {
		if content == nil {
			return nil
		}
		return send(*content)
	})
}
