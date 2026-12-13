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
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

// APIKeyResponse key response
type APIKeyResponse struct {
	TenantID   string  `json:"tenant_id"`
	Token      string  `json:"token"`
	DialogID   *string `json:"dialog_id,omitempty"`
	Source     *string `json:"source,omitempty"`
	Beta       *string `json:"beta,omitempty"`
	CreateTime *int64  `json:"create_time,omitempty"`
	UpdateTime *int64  `json:"update_time,omitempty"`
}

// ListAPIKeys list all API keys for a tenant
func (s *SystemService) ListAPIKeys(tenantID string) ([]*APIKeyResponse, error) {
	apiTokenDAO := dao.NewAPITokenDAO()
	keys, err := apiTokenDAO.GetByTenantID(tenantID)
	if err != nil {
		return nil, err
	}

	responses := make([]*APIKeyResponse, len(keys))
	for i, key := range keys {
		if key.Beta == nil || *key.Beta == "" {
			beta, err := apiTokenDAO.BackfillBeta(tenantID, key.Token, utility.GenerateBetaAPIToken(utility.GenerateAPIToken()))
			if err != nil {
				return nil, err
			}
			key.Beta = &beta
		}
		responses[i] = &APIKeyResponse{
			TenantID:   key.TenantID,
			Token:      key.Token,
			DialogID:   key.DialogID,
			Source:     key.Source,
			Beta:       key.Beta,
			CreateTime: key.CreateTime,
			UpdateTime: key.UpdateTime,
		}
	}

	return responses, nil
}

// CreateAPIKeyRequest create key request
type CreateAPIKeyRequest struct {
	Name string `json:"name" form:"name"`
}

// CreateAPIKey creates a new API key for a tenant
func (s *SystemService) CreateAPIKey(tenantID string, req *CreateAPIKeyRequest) (*APIKeyResponse, error) {
	apiTokenDAO := dao.NewAPITokenDAO()

	// Generate key and beta values
	// key: "multirag-" + secrets.token_urlsafe(32)
	apiToken := utility.GenerateAPIToken()
	// beta: generate_confirmation_token().replace("multirag-", "")[:32]
	betaAPIKey := utility.GenerateBetaAPIToken(utility.GenerateAPIToken())

	apiTokenData := &entity.APIToken{
		TenantID: tenantID,
		Token:    apiToken,
		Beta:     &betaAPIKey,
	}

	if err := apiTokenDAO.Create(apiTokenData); err != nil {
		return nil, err
	}

	return &APIKeyResponse{
		TenantID:   apiTokenData.TenantID,
		Token:      apiTokenData.Token,
		DialogID:   apiTokenData.DialogID,
		Source:     apiTokenData.Source,
		Beta:       apiTokenData.Beta,
		CreateTime: apiTokenData.CreateTime,
		UpdateTime: apiTokenData.UpdateTime,
	}, nil
}

// DeleteAPIKey deletes an API key by tenant ID and key value
func (s *SystemService) DeleteAPIKey(tenantID, key string) error {
	apiTokenDAO := dao.NewAPITokenDAO()
	_, err := apiTokenDAO.DeleteByTenantIDAndToken(tenantID, key)
	return err
}
