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

import (
	"strings"
	"time"
)

// User user model
type User struct {
	AccountKind     string     `gorm:"column:account_kind;size:16;not null;default:local" json:"account_kind"`
	ID              string     `gorm:"column:id;size:32;primaryKey" json:"id"`
	AccessToken     *string    `gorm:"column:access_token;size:255;index" json:"-"`
	Nickname        string     `gorm:"column:nickname;size:100;not null;index" json:"nickname"`
	Password        *string    `gorm:"column:password;size:255;index" json:"-"`
	Email           string     `gorm:"column:email;size:255;not null;uniqueIndex:idx_user_email_unique" json:"email"`
	Avatar          *string    `gorm:"column:avatar;type:text" json:"avatar,omitempty"`
	Language        *string    `gorm:"column:language;size:32;index;default:'English'" json:"language,omitempty"`
	ColorSchema     *string    `gorm:"column:color_schema;size:32;index;default:'Bright'" json:"color_schema,omitempty"`
	Timezone        *string    `gorm:"column:timezone;size:64;index;default:'UTC+8\tAsia/Shanghai'" json:"timezone,omitempty"`
	LastLoginTime   *time.Time `gorm:"column:last_login_time;index" json:"last_login_time,omitempty"`
	IsAuthenticated bool       `gorm:"column:is_authenticated;type:boolean;not null;default:true;index" json:"is_authenticated"`
	IsActive        bool       `gorm:"column:is_active;type:boolean;not null;default:true;index" json:"is_active"`
	IsAnonymous     bool       `gorm:"column:is_anonymous;type:boolean;not null;default:false;index" json:"is_anonymous"`
	LoginChannel    *string    `gorm:"column:login_channel;index" json:"login_channel,omitempty"`
	Status          *string    `gorm:"column:status;size:1;default:1;index" json:"status"`
	IsSuperuser     *bool      `gorm:"column:is_superuser;index" json:"is_superuser,omitempty"`
	BaseModel
}

// TableName specify table name
func (User) TableName() string {
	return "t_ai_users"
}

// CanSignIn reports whether the account may authenticate at all: a valid
// status, active, authenticated and not anonymous. Every Go path that turns
// a credential into a user checks it, as Python loads only valid accounts.
func (u *User) CanSignIn() bool {
	return u != nil && u.Status != nil && *u.Status == "1" && u.IsActive && u.IsAuthenticated && !u.IsAnonymous
}

// SignedOut reports whether the user's web sessions were ended: logout
// prefixes the stored access token with INVALID_.
func (u *User) SignedOut() bool {
	return u != nil && u.AccessToken != nil && strings.HasPrefix(*u.AccessToken, "INVALID_")
}
