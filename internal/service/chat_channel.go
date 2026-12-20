// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package service

import (
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

var ErrInvalidChannel = errors.New("invalid channel settings or unavailable dialog")

type ChatChannelService struct {
	tenantDAO      *dao.TenantDAO
	chatChannelDAO *dao.ChatChannelDAO
	chatDAO        *dao.ChatDAO
	userTenantDAO  *dao.UserTenantDAO
}

func NewChatChannelService() *ChatChannelService {
	return &ChatChannelService{
		chatChannelDAO: dao.NewChatChannel(),
		tenantDAO:      dao.NewTenantDAO(),
		chatDAO:        dao.NewChatDAO(),
		userTenantDAO:  dao.NewUserTenantDAO(),
	}
}

func (s *ChatChannelService) Insert(channel *entity.ChatChannel) error {
	if channel == nil {
		return errors.New("channel is nil")
	}
	if channel.ID == "" {
		channel.ID = utility.GenerateUUID()
	}
	// In the shared schema, only the control plane can activate a binding.
	// Even an unbound status=1 row would reserve a provider account.
	controlled, err := dao.HasChannelControl(dao.DB)
	if err != nil {
		return err
	}
	if controlled {
		channel.Status = 0
	} else if channel.Status == 0 {
		channel.Status = 1
	}
	return s.chatChannelDAO.ForActor(channel.TenantID).Create(channel)
}

func (s *ChatChannelService) GetByID(id string) (*entity.ChatChannel, error) {
	if id == "" {
		return nil, errors.New("id is empty")
	}
	return s.chatChannelDAO.GetByIDOnly(id)
}

func (s *ChatChannelService) List(tenantID string) ([]*entity.ChatChannelListResponse, error) {
	if tenantID == "" {
		return nil, dao.ErrChannelAccess
	}
	return s.chatChannelDAO.ForActor(tenantID).ListByTenantID(tenantID)
}

func (s *ChatChannelService) CreateChatChannel(tenantID, name, channelType string, config entity.JSONMap, chatID *string) (*entity.ChatChannel, error) {
	if tenantID == "" {
		return nil, dao.ErrChannelAccess
	}
	name, channelType = strings.TrimSpace(name), strings.TrimSpace(channelType)
	if name == "" || channelType == "" || utf8.RuneCountInString(name) > 128 || utf8.RuneCountInString(channelType) > 128 || config == nil {
		return nil, ErrInvalidChannel
	}
	if chatID != nil && *chatID == "" {
		chatID = nil
	}
	if chatID != nil {
		dialog, err := s.chatDAO.GetByIDAndStatus(*chatID, "1")
		if err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return nil, ErrInvalidChannel
			}
			return nil, err
		}
		if dialog.TenantID != tenantID {
			return nil, dao.ErrChannelAccess
		}
	}
	row := &entity.ChatChannel{
		ID:       utility.GenerateUUID(),
		TenantID: tenantID,
		Name:     name,
		Channel:  channelType,
		Config:   config,
		ChatID:   chatID,
		Status:   0,
	}

	if err := s.Insert(row); err != nil {
		return nil, err
	}

	created, err := s.GetByID(row.ID)
	if err != nil {
		return nil, fmt.Errorf("failed to load created chat channel: %w", err)
	}
	return created, nil
}

func (s *ChatChannelService) accessible(userID, channelID string) (*entity.ChatChannel, bool, error) {
	if userID == "" {
		return nil, false, nil
	}
	channel, err := s.chatChannelDAO.ForActor(userID).GetByIDOnly(channelID)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) || errors.Is(err, dao.ErrChannelAccess) {
			return nil, false, nil
		}
		return nil, false, err
	}

	if channel.TenantID == userID {
		return channel, true, nil
	}
	if _, err := s.tenantDAO.GetByID(channel.TenantID); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, false, nil
		}
		return nil, false, err
	}

	if channel.Managed {
		return nil, false, nil
	}
	tenantIDs, err := s.userTenantDAO.GetTenantIDsByUserID(userID)
	if err != nil {
		return nil, false, err
	}
	for _, tenantID := range tenantIDs {
		if tenantID == channel.TenantID {
			return channel, true, nil
		}
	}

	return nil, false, nil
}

func (s *ChatChannelService) GetChatChannel(userID, channelID string) (*entity.ChatChannel, common.ErrorCode, error) {
	channel, ok, err := s.accessible(userID, channelID)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if !ok {
		return nil, common.CodeAuthenticationError, dao.ErrChannelAccess
	}

	return channel, common.CodeSuccess, nil
}

func (s *ChatChannelService) UpdateChatChannel(userID, channelID string, req map[string]interface{}) (*entity.ChatChannel, common.ErrorCode, error) {
	channel, ok, err := s.accessible(userID, channelID)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if !ok || channel.Managed {
		return nil, common.CodeAuthenticationError, dao.ErrChannelAccess
	}

	updates := map[string]interface{}{}

	if value, exists := req["name"]; exists {
		name, ok := value.(string)
		name = strings.TrimSpace(name)
		if !ok || name == "" || utf8.RuneCountInString(name) > 128 {
			return nil, common.CodeDataError, ErrInvalidChannel
		}
		updates["name"] = name
	}

	if value, exists := req["config"]; exists {
		config, ok := value.(map[string]interface{})
		if !ok {
			return nil, common.CodeDataError, errors.New("config must be object")
		}
		updates["config"] = entity.JSONMap(config)
	}

	if value, exists := req["chat_id"]; exists {
		if value == nil || value == "" {
			updates["chat_id"] = nil
		} else {
			chatID, ok := value.(string)
			if !ok {
				return nil, common.CodeDataError, errors.New("chat_id must be string or null")
			}
			dialog, err := s.chatDAO.GetByIDAndStatus(chatID, "1")
			if err != nil {
				if errors.Is(err, gorm.ErrRecordNotFound) {
					return nil, common.CodeDataError, ErrInvalidChannel
				}
				return nil, common.CodeServerError, err
			}
			if dialog.TenantID != channel.TenantID {
				return nil, common.CodeAuthenticationError, dao.ErrChannelAccess
			}
			updates["chat_id"] = chatID
		}
	}

	if len(updates) == 0 || len(updates) != len(req) {
		return nil, common.CodeDataError, ErrInvalidChannel
	}
	if err := s.chatChannelDAO.ForActor(userID).UpdateByID(channelID, channel.TenantID, updates); err != nil {
		if errors.Is(err, dao.ErrChannelAccess) {
			return nil, common.CodeAuthenticationError, err
		}
		if errors.Is(err, dao.ErrChannelConfig) || errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeDataError, err
		}
		return nil, common.CodeServerError, err
	}

	updated, err := s.chatChannelDAO.GetByID(channelID, channel.TenantID)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeDataError, errors.New("Can't find this chat channel!")
		}
		return nil, common.CodeServerError, err
	}
	return updated, common.CodeSuccess, nil
}

func (s *ChatChannelService) DeleteChatChannel(userID, channelID string) (bool, common.ErrorCode, error) {
	channel, ok, err := s.accessible(userID, channelID)
	if err != nil {
		return false, common.CodeServerError, err
	}
	if !ok || channel.Managed {
		return false, common.CodeAuthenticationError, dao.ErrChannelAccess
	}

	if err := s.chatChannelDAO.ForActor(userID).DeleteByID(channelID, channel.TenantID); err != nil {
		if errors.Is(err, dao.ErrChannelAccess) || errors.Is(err, gorm.ErrRecordNotFound) {
			return false, common.CodeAuthenticationError, dao.ErrChannelAccess
		}
		return false, common.CodeServerError, err
	}
	return true, common.CodeSuccess, nil
}
