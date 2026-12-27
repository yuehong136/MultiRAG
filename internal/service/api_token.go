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
	"time"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

// APIKeyResponse key response
type APIKeyResponse struct {
	TenantID   string     `json:"tenant_id"`
	Token      string     `json:"token"`
	DialogID   *string    `json:"dialog_id,omitempty"`
	Source     *string    `json:"source,omitempty"`
	Beta       *string    `json:"beta,omitempty"`
	CreateTime *int64     `json:"create_time,omitempty"`
	CreateDate *time.Time `json:"create_date,omitempty"`
	UpdateTime *int64     `json:"update_time,omitempty"`
	UpdateDate *time.Time `json:"update_date,omitempty"`
}

// ListAPIKeys list all API keys for a tenant
func (s *SystemService) ListAPIKeys(ctx context.Context, tenantID string) ([]*APIKeyResponse, error) {
	apiTokenDAO := dao.NewAPITokenDAO()
	keys, err := apiTokenDAO.GetByTenantID(ctx, dao.DB, tenantID)
	if err != nil {
		return nil, err
	}

	responses := make([]*APIKeyResponse, len(keys))
	for i, key := range keys {
		if key.Beta == nil || *key.Beta == "" {
			key, err = apiTokenDAO.BackfillBeta(ctx, dao.DB, tenantID, key.Token, utility.GenerateBetaAPIToken())
			if err != nil {
				return nil, err
			}
		}
		responses[i] = apiKeyResponse(key)
	}

	return responses, nil
}

// CreateAPIKeyRequest create key request
type CreateAPIKeyRequest struct {
	Name string `json:"name" form:"name"`
}

// CreateAPIKey creates a new API key for a tenant
func (s *SystemService) CreateAPIKey(ctx context.Context, tenantID string, req *CreateAPIKeyRequest) (*APIKeyResponse, error) {
	apiTokenDAO := dao.NewAPITokenDAO()

	// Generate key and beta values
	// key: "multirag-" + secrets.token_urlsafe(32)
	apiToken := utility.GenerateAPIToken()
	// Beta is an independent compact UUID.
	betaAPIKey := utility.GenerateBetaAPIToken()

	apiTokenData := &entity.APIToken{
		TenantID: tenantID,
		Token:    apiToken,
		Beta:     &betaAPIKey,
	}

	if err := apiTokenDAO.Create(ctx, dao.DB, apiTokenData); err != nil {
		return nil, err
	}

	return apiKeyResponse(apiTokenData), nil
}

func apiKeyResponse(key *entity.APIToken) *APIKeyResponse {
	return &APIKeyResponse{
		TenantID:   key.TenantID,
		Token:      key.Token,
		DialogID:   key.DialogID,
		Source:     key.Source,
		Beta:       key.Beta,
		CreateTime: key.CreateTime,
		CreateDate: key.CreateDate,
		UpdateTime: key.UpdateTime,
		UpdateDate: key.UpdateDate,
	}
}

// DeleteAPIKey deletes an API key by tenant ID and key value
func (s *SystemService) DeleteAPIKey(ctx context.Context, tenantID, key string) error {
	apiTokenDAO := dao.NewAPITokenDAO()
	_, err := apiTokenDAO.DeleteByTenantIDAndToken(ctx, dao.DB, tenantID, key)
	return err
}
