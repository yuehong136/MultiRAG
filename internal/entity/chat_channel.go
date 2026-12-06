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
	ID         string  `gorm:"column:id;primaryKey;size:32" json:"id"`
	TenantID   string  `gorm:"column:tenant_id;size:32;not null;index" json:"tenant_id"`
	Name       string  `gorm:"column:name;size:128;not null" json:"name"`
	Channel    string  `gorm:"column:channel;size:128;not null;index" json:"channel"`
	Config     JSONMap `gorm:"column:config;type:jsonb;not null" json:"config"`
	ChatID     *string `gorm:"column:chat_id;size:32;index" json:"chat_id,omitempty"`
	Status     int     `gorm:"column:status;index;not null;default:0" json:"status"`
	Generation int     `gorm:"column:generation;not null;default:1" json:"generation"`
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
