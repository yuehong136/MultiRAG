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

// ChatChannel chat channel model
type ChatChannel struct {
	ID         string  `gorm:"column:id;primaryKey;size:32;uniqueIndex:uq_chat_channels_tenant_scope;uniqueIndex:uq_chat_channels_identity_scope" json:"id"`
	TenantID   string  `gorm:"column:tenant_id;size:32;not null;uniqueIndex:uq_chat_channels_tenant_scope;uniqueIndex:uq_chat_channels_identity_scope;index:ix_chat_channels_tenant_channel;index:ix_chat_channels_tenant_status" json:"tenant_id"`
	Name       string  `gorm:"column:name;size:128;not null" json:"name"`
	Channel    string  `gorm:"column:channel;size:128;not null;uniqueIndex:uq_chat_channels_identity_scope;index:ix_chat_channels_tenant_channel" json:"channel"`
	Config     JSONMap `gorm:"column:config;type:jsonb;not null;default:'{}'" json:"config"`
	ChatID     *string `gorm:"column:chat_id;size:32;index" json:"chat_id"`
	Status     int     `gorm:"column:status;type:integer;index:ix_chat_channels_tenant_status;not null;default:0;check:ck_chat_channels_status,status IN (0,1)" json:"status"`
	Generation int     `gorm:"column:generation;type:integer;not null;default:1;check:ck_chat_channels_generation,generation >= 1" json:"generation"`
	Managed    bool    `gorm:"-" json:"-"`
	BaseModel
}

// TableName specify table name
func (ChatChannel) TableName() string {
	return "t_ai_chat_channels"
}

type ChatChannelListResponse struct {
	ID         string  `json:"id"`
	Name       string  `json:"name"`
	Channel    string  `json:"channel"`
	ChatID     *string `json:"chat_id"`
	Status     int     `json:"status"`
	DialogName *string `json:"dialog_name"` // Dialog.name.alias("dialog_name")
}
