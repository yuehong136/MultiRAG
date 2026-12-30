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

package entity

import "encoding/json"

// Chat chat model (mapped to dialog table)
type Chat struct {
	ID             string   `gorm:"column:id;primaryKey;size:32" json:"id"`
	TenantID       string   `gorm:"column:tenant_id;size:32;not null;index" json:"tenant_id"`
	Name           *string  `gorm:"column:name;size:255;index" json:"name,omitempty"`
	Description    *string  `gorm:"column:description;type:text" json:"description,omitempty"`
	Icon           *string  `gorm:"column:icon;type:text" json:"icon,omitempty"`
	Language       *string  `gorm:"column:language;size:32;index" json:"language,omitempty"`
	LLMID          string   `gorm:"column:llm_id;size:128;not null" json:"llm_id"`
	TenantLLMID    *string  `gorm:"column:tenant_llm_id;size:32;index" json:"tenant_llm_id,omitempty"`
	LLMSetting     JSONMap  `gorm:"column:llm_setting;type:jsonb;not null" json:"llm_setting"`
	PromptType     string   `gorm:"column:prompt_type;size:16;not null;default:'simple';index" json:"prompt_type"`
	PromptConfig   JSONMap  `gorm:"column:prompt_config;type:jsonb;not null" json:"prompt_config"`
	MetaDataFilter *JSONMap `gorm:"column:meta_data_filter;type:jsonb" json:"meta_data_filter,omitempty"`
	// Apply defaults only to omitted request fields. GORM defaults replace explicit zeroes.
	SimilarityThreshold    float64   `gorm:"column:similarity_threshold" json:"similarity_threshold"`
	VectorSimilarityWeight float64   `gorm:"column:vector_similarity_weight" json:"vector_similarity_weight"`
	TopN                   int64     `gorm:"column:top_n" json:"top_n"`
	TopK                   int64     `gorm:"column:top_k" json:"top_k"`
	DoRefer                string    `gorm:"column:do_refer;size:1;not null" json:"do_refer"`
	RerankID               string    `gorm:"column:rerank_id;size:128;not null;default:''" json:"rerank_id"`
	TenantRerankID         *string   `gorm:"column:tenant_rerank_id;size:32;index" json:"tenant_rerank_id,omitempty"`
	KBIDs                  JSONSlice `gorm:"column:kb_ids;type:jsonb;not null" json:"kb_ids"`
	SearchMode             *JSONMap  `gorm:"column:search_mode;type:jsonb" json:"search_mode,omitempty"`
	Status                 *string   `gorm:"column:status;size:1;index" json:"status,omitempty"`
	BaseModel
}

// TableName specify table name
func (Chat) TableName() string {
	return "t_ai_dialogs"
}

// ChatSession stores the messages and references for a chat session.
type ChatSession struct {
	ID        string          `gorm:"column:id;primaryKey;size:32" json:"id"`
	DialogID  string          `gorm:"column:dialog_id;size:32;not null;index" json:"dialog_id"`
	Name      *string         `gorm:"column:name;size:255;index" json:"name,omitempty"`
	Message   json.RawMessage `gorm:"column:message;type:jsonb" json:"message,omitempty"`
	Reference json.RawMessage `gorm:"column:reference;type:jsonb" json:"reference"`
	UserID    *string         `gorm:"column:user_id;size:255;index" json:"user_id,omitempty"`
	BaseModel
}

// TableName specify table name
func (ChatSession) TableName() string {
	return "t_ai_conversations"
}

// ChatListItem includes only the owner profile fields visible in a list.
type ChatListItem struct {
	Chat
	Nickname     string  `gorm:"column:nickname" json:"nickname"`
	TenantAvatar *string `gorm:"column:tenant_avatar" json:"tenant_avatar,omitempty"`
}
