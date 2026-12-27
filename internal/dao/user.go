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

package dao

import (
	"context"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/entity"
)

// UserDAO user data access object
type UserDAO struct{}

// NewUserDAO create user DAO
func NewUserDAO() *UserDAO {
	return &UserDAO{}
}

// GetNicknameByID reads the actor in the same transaction that locked the canvas.
func (dao *UserDAO) GetNicknameByID(tx *gorm.DB, id string) (string, error) {
	var nickname string
	err := tx.Model(&entity.User{}).Where("id = ?", id).Select("COALESCE(nickname, '')").Scan(&nickname).Error
	return nickname, err
}

// Create create user
func (dao *UserDAO) Create(user *entity.User) error {
	return DB.Create(user).Error
}

// GetByID get user by ID
func (dao *UserDAO) GetByID(ctx context.Context, id uint) (*entity.User, error) {
	var user entity.User
	err := DB.WithContext(ctx).First(&user, id).Error
	if err != nil {
		return nil, err
	}
	return &user, nil
}

// GetByUserID gets a user by its platform id (User.id), the web session subject.
func (dao *UserDAO) GetByUserID(id string) (*entity.User, error) {
	return dao.GetByUserIDWithContext(context.Background(), id)
}

func (dao *UserDAO) GetByUserIDWithContext(ctx context.Context, id string) (*entity.User, error) {
	var user entity.User
	if err := DB.WithContext(ctx).Where("id = ?", id).First(&user).Error; err != nil {
		return nil, err
	}
	return &user, nil
}

// GetByEmail get user by email
func (dao *UserDAO) GetByEmail(email string) (*entity.User, error) {
	return dao.GetByEmailWithContext(context.Background(), email)
}

func (dao *UserDAO) GetByEmailWithContext(ctx context.Context, email string) (*entity.User, error) {
	var user entity.User
	query := DB.WithContext(ctx).Where("email = ?", email)
	err := query.First(&user).Error
	if err != nil {
		return nil, err
	}
	return &user, nil
}

// GetByAccessToken get user by access token
func (dao *UserDAO) GetByAccessToken(token string) (*entity.User, error) {
	return dao.GetByAccessTokenWithContext(context.Background(), token)
}

func (dao *UserDAO) GetByAccessTokenWithContext(ctx context.Context, token string) (*entity.User, error) {
	var user entity.User
	err := DB.WithContext(ctx).Where("access_token = ?", token).First(&user).Error
	if err != nil {
		return nil, err
	}
	return &user, nil
}

// GetByTenantID get user by tenant ID (tenant_id equals the owner user's id)
func (dao *UserDAO) GetByTenantID(tenantID string) (*entity.User, error) {
	return dao.GetByTenantIDWithContext(context.Background(), tenantID)
}

func (dao *UserDAO) GetByTenantIDWithContext(ctx context.Context, tenantID string) (*entity.User, error) {
	var user entity.User
	err := DB.WithContext(ctx).Where("id = ?", tenantID).First(&user).Error
	if err != nil {
		return nil, err
	}
	return &user, nil
}

// Update update user
func (dao *UserDAO) Update(user *entity.User) error {
	return DB.Save(user).Error
}

// UpdateAccessToken update user's access token
func (dao *UserDAO) UpdateAccessToken(user *entity.User, token string) error {
	// A logout that began before a new login cannot revoke that later session.
	// Keep GORM's update destination separate from the marker in WHERE.
	// Mutating the loaded user would also change the pointed-to value before
	// binding it, leaving the current session active even on a successful SQL call.
	return DB.Model(&entity.User{}).Where("id = ?", user.ID).
		Where(map[string]any{"access_token": user.AccessToken}).Update("access_token", token).Error
}

// UserListFilter is the validated administrator query. Status refers to
// account activation, independently of the soft-deletion marker.
type UserListFilter struct {
	Offset, Limit  int
	Keyword, Order string
	Active         *bool
	Desc           bool
}

func (dao *UserDAO) List(ctx context.Context, filter UserListFilter) ([]*entity.User, error) {
	var users []*entity.User
	query := DB.WithContext(ctx).Model(&entity.User{}).Select("email", "nickname", "create_time", "is_active", "is_superuser")
	if filter.Keyword != "" {
		escaped := strings.NewReplacer("!", "!!", "%", "!%", "_", "!_").Replace(filter.Keyword)
		pattern := "%" + escaped + "%"
		query = query.Where("(LOWER(email) LIKE LOWER(?) ESCAPE '!' OR LOWER(nickname) LIKE LOWER(?) ESCAPE '!')", pattern, pattern)
	}
	if filter.Active != nil {
		query = query.Where("is_active = ?", *filter.Active)
	}
	if filter.Limit > 0 {
		query = query.Offset(filter.Offset).Limit(filter.Limit)
	}
	query = query.Order(clause.OrderByColumn{Column: clause.Column{Name: filter.Order}, Desc: filter.Desc}).Order("id")
	err := query.Find(&users).Error
	return users, err
}

// Delete delete user
func (dao *UserDAO) Delete(id uint) error {
	return DB.Delete(&entity.User{}, id).Error
}

// DeleteByID delete user by string ID (soft delete - set status to 0)
func (dao *UserDAO) DeleteByID(id string) error {
	return DB.Model(&entity.User{}).Where("id = ?", id).Update("status", "0").Error
}

// HardDelete hard delete user by string ID
func (dao *UserDAO) HardDelete(id string) error {
	return DB.Unscoped().Where("id = ?", id).Delete(&entity.User{}).Error
}

// ListByEmail list users by email (only active users with status != "0")
// Returns all users matching the given email address
func (dao *UserDAO) ListByEmail(email string) ([]*entity.User, error) {
	var users []*entity.User
	err := DB.Where("email = ?", email).Find(&users).Error
	return users, err
}
