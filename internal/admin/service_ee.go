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

package admin

import (
	"context"
	"errors"
	"fmt"
	"gorm.io/gorm"
	"multirag/internal/dao"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service"
)

// ListRoles list all roles
func (s *Service) ListRoles() ([]map[string]interface{}, error) {
	result := []map[string]interface{}{
		{
			"command": "list_roles",
			"error":   "'list roles' is not supported",
		},
	}

	return result, nil
}

// CreateRole create a new role
func (s *Service) CreateRole(roleName, description string) (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command":     "create_role",
		"role_name":   roleName,
		"description": description,
		"error":       "'create role' is not supported",
	}

	return result, nil
}

// ShowRole get role details
func (s *Service) ShowRole(roleName string) (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command":   "show_role",
		"role_name": roleName,
		"error":     "'show role' is not supported",
	}

	return result, nil

}

// UpdateRole update role
func (s *Service) UpdateRole(roleName, description string) (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command":     "update_role",
		"role_name":   roleName,
		"description": description,
		"error":       "'update role' is not supported",
	}

	return result, nil
}

// DropRole delete role
func (s *Service) DropRole(roleName string) (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command":   "drop_role",
		"role_name": roleName,
		"error":     "'drop role' is not supported",
	}

	return result, nil
}

// ShowRolePermission get role permissions
func (s *Service) ShowRolePermission(roleName string) (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command":   "show_role_permission",
		"role_name": roleName,
		"error":     "'show role permissions' is not supported",
	}

	return result, nil
}

// GrantRolePermission grant permission to role
func (s *Service) GrantRolePermission(roleName string, actions []string, resource string) (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command":   "grant_role_permission",
		"role_name": roleName,
		"actions":   actions,
		"resource":  resource,
		"error":     "'grant role permission' is not supported",
	}

	return result, nil
}

// RevokeRolePermission revoke permission from role
func (s *Service) RevokeRolePermission(roleName string, actions []string, resource string) (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command":   "revoke_role_permission",
		"role_name": roleName,
		"actions":   actions,
		"resource":  resource,
		"error":     "'revoke role permission' is not supported",
	}

	return result, nil
}

// ShowUserActivity show user activity
func (s *Service) ShowUserActivity(ctx context.Context, email string, days int) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"email":    user.Email,
		"nickname": user.Nickname,
		"days":     days,
		"error":    "'show user activity' is not supported",
	}

	return result, nil
}

// ShowUserDatasetSummary show user dataset summary
func (s *Service) ShowUserDatasetSummary(ctx context.Context, email, dataset string) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"email":    user.Email,
		"nickname": user.Nickname,
		"dataset":  dataset,
		"error":    "'show user dataset summary' is not supported",
	}

	return result, nil
}

// GetUserSummary get user summary
func (s *Service) ShowUserSummary(ctx context.Context, email string) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"email":    user.Email,
		"nickname": user.Nickname,
		"error":    "'show user summary' is not supported",
	}

	return result, nil
}

// ShowUserStorage show user storage
func (s *Service) ShowUserStorage(ctx context.Context, email string) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"email":    user.Email,
		"nickname": user.Nickname,
		"error":    "'show user storage' is not supported",
	}

	return result, nil
}

// ShowUserQuota show user quota
func (s *Service) ShowUserQuota(ctx context.Context, email string) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"email":    user.Email,
		"nickname": user.Nickname,
		"error":    "'show user quota' is not supported",
	}

	return result, nil
}

// ShowUserIndex show user index
func (s *Service) ShowUserIndex(ctx context.Context, email string) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"email":    user.Email,
		"nickname": user.Nickname,
		"error":    "'show user index' is not supported",
	}

	return result, nil
}

// UpdateUserRole update user role
func (s *Service) UpdateUserRole(ctx context.Context, email, roleName string) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"command":  "update_user_role",
		"role":     roleName,
		"email":    user.Email,
		"nickname": user.Nickname,
		"error":    "'update user role' is not supported",
	}

	return result, nil
}

// ShowUserPermission show user permissions
func (s *Service) ShowUserPermission(ctx context.Context, email string) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"command":  "show_user_permission",
		"email":    user.Email,
		"nickname": user.Nickname,
		"error":    "'show user permission' is not supported",
	}

	return result, nil
}

// ShowUsersSummary show users summary
func (s *Service) ShowUsersSummary() (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command": "show_users_summary",
		"error":   "'show users summary' is not supported",
	}

	return result, nil
}

// ShowUsersActivity show users activity
func (s *Service) ShowUsersActivity(days, windows *int) (map[string]interface{}, error) {
	daysInt := 0
	if days != nil {
		daysInt = *days
	}
	windowsInt := 0
	if windows != nil {
		windowsInt = *windows
	}
	result := map[string]interface{}{
		"days":    daysInt,
		"windows": windowsInt,
		"command": "show_users_activity",
		"error":   "'show users activity' is not supported",
	}

	return result, nil
}

// ListUsersReports list users reports
func (s *Service) ListUsersReports(pageIndex, pageSize int, status, plan *string, days *int) (map[string]interface{}, error) {

	statusStr := "all"
	if status != nil {
		statusStr = *status
	}
	planStr := "all"
	daysInt := 0
	if days != nil {
		daysInt = *days
	}
	if plan != nil {
		planStr = *plan
	}

	result := map[string]interface{}{
		"page_index": pageIndex,
		"page_size":  pageSize,
		"status":     statusStr,
		"plan":       planStr,
		"days":       daysInt,
		"command":    "list_users_reports",
		"error":      "'List users reports' is not supported",
	}

	return result, nil
}

// ListUsersStorage list users storage
func (s *Service) ListUsersStorage(pageIndex, pageSize, top int) (map[string]interface{}, error) {

	result := map[string]interface{}{
		"page_index": pageIndex,
		"page_size":  pageSize,
		"top":        top,
		"command":    "list_users_storage",
		"error":      "'List users storage' is not supported",
	}

	return result, nil
}

// ListUsersDocuments list users documents
func (s *Service) ListUsersDocuments(pageIndex, pageSize, top int) (map[string]interface{}, error) {

	result := map[string]interface{}{
		"page_index": pageIndex,
		"page_size":  pageSize,
		"top":        top,
		"command":    "list_users_documents",
		"error":      "'List users documents' is not supported",
	}

	return result, nil
}

// ListUsersIndex list users index
func (s *Service) ListUsersIndex(pageIndex, pageSize, top int) (map[string]interface{}, error) {

	result := map[string]interface{}{
		"page_index": pageIndex,
		"page_size":  pageSize,
		"top":        top,
		"command":    "list_users_index",
		"error":      "'List users index' is not supported",
	}

	return result, nil
}

// ListUsersQuota list users quota
func (s *Service) ListUsersQuota(pageIndex, pageSize, top int, quotaThreshold *int, plan *string, days *int) (map[string]interface{}, error) {

	quotaThresholdInt := 0
	if quotaThreshold != nil {
		quotaThresholdInt = *quotaThreshold
	}
	planStr := "all"
	daysInt := 0
	if days != nil {
		daysInt = *days
	}
	if plan != nil {
		planStr = *plan
	}

	result := map[string]interface{}{
		"page_index":      pageIndex,
		"page_size":       pageSize,
		"top":             top,
		"quota_threshold": quotaThresholdInt,
		"plan":            planStr,
		"days":            daysInt,
		"command":         "list_users_quota",
		"error":           "'List users quota' is not supported",
	}

	return result, nil
}

// ShowUsersQuotaSummary show users quota summary
func (s *Service) ShowUsersQuotaSummary() (map[string]interface{}, error) {

	result := map[string]interface{}{
		"command": "show_users_quota_summary",
		"error":   "'Show users quota summary' is not supported",
	}

	return result, nil
}

// ShowDataSummary show data summary
func (s *Service) ShowDataSummary() (map[string]interface{}, error) {

	result := map[string]interface{}{
		"command": "show_data_summary",
		"error":   "'Show data summary' is not supported",
	}

	return result, nil
}

// ShowDataOrphan show data orphan
func (s *Service) ShowDataOrphan() (map[string]interface{}, error) {

	result := map[string]interface{}{
		"command": "show_data_orphan",
		"error":   "'Show data orphan' is not supported",
	}

	return result, nil
}

// ShowDataStorage show data storage
func (s *Service) ShowDataStorage() (map[string]interface{}, error) {

	result := map[string]interface{}{
		"command": "show_data_storage",
		"error":   "'Show data storage' is not supported",
	}

	return result, nil
}

// ShowDataIndex show data index
func (s *Service) ShowDataIndex() (map[string]interface{}, error) {

	result := map[string]interface{}{
		"command": "show_data_index",
		"error":   "'Show data index' is not supported",
	}

	return result, nil
}

// PurgeOrphanData purge orphan data
func (s *Service) PurgeOrphanData(preview bool) (map[string]interface{}, error) {

	result := map[string]interface{}{
		"command": "purge_orphan_data",
		"preview": preview,
		"error":   "'Purge orphan data' is not supported",
	}

	return result, nil
}

// PurgeUserData purge user data
func (s *Service) PurgeUserData(ctx context.Context, email string, preview bool) (map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"email":    user.Email,
		"nickname": user.Nickname,
		"preview":  preview,
		"error":    "'Purge user data' is not supported",
	}

	return result, nil
}

// PurgeUsersData purge users data
func (s *Service) PurgeUsersData(preview bool, days int, userPlan *string, userActivity *string) (map[string]interface{}, error) {

	plan := "all"
	activity := "all"
	if userPlan != nil {
		plan = *userPlan
	}
	if userActivity != nil {
		activity = *userActivity
	}

	result := map[string]interface{}{
		"command":  "purge_users_data",
		"preview":  preview,
		"days":     days,
		"plan":     plan,
		"activity": activity,
		"error":    "'Purge users data' is not supported",
	}

	return result, nil
}

func (s *Service) enterpriseUser(ctx context.Context, email string) (*entity.User, error) {
	user, err := s.userDAO.GetByEmail(ctx, dao.DB, email)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrUserNotFound
	}
	return user, err
}

func (s *Service) ShowIngestionTasksSummary() (map[string]interface{}, error) {

	result := map[string]interface{}{
		"command": "show_ingestion_tasks_summary",
		"error":   "'Show ingestion tasks summary' is not supported",
	}

	return result, nil
}

func (s *Service) ListIngestionTasksByCondition(ctx context.Context, email, status *string) ([]map[string]interface{}, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	if email == nil && status == nil {
		return nil, fmt.Errorf("email or status are required")
	}

	element := map[string]interface{}{
		"command": "list_ingestion_tasks_by_condition",
		"error":   "'List ingestion tasks by condition' is not supported",
	}

	if email != nil {
		element["email"] = *email
	}
	if status != nil {
		element["status"] = *status
	}

	return []map[string]interface{}{element}, nil
}

func (s *Service) StopIngestionTasksByCondition(tasks []string, email, status *string) ([]map[string]interface{}, error) {

	if email == nil && status == nil {
		return nil, fmt.Errorf("email or status are required")
	}

	element := map[string]interface{}{
		"command": "stop_ingestion_tasks_by_condition",
		"tasks":   tasks,
		"error":   "'Stop ingestion tasks by condition' is not supported",
	}

	if email != nil {
		element["email"] = *email
	}
	if status != nil {
		element["status"] = *status
	}

	return []map[string]interface{}{element}, nil
}

func (s *Service) RemoveIngestionTasksByCondition(tasks []string, email, status *string) ([]map[string]interface{}, error) {

	if email == nil && status == nil {
		return nil, fmt.Errorf("email or status are required")
	}

	element := map[string]interface{}{
		"command": "remove_ingestion_tasks_by_condition",
		"tasks":   tasks,
		"error":   "'Remove ingestion tasks by condition' is not supported",
	}

	if email != nil {
		element["email"] = *email
	}
	if status != nil {
		element["status"] = *status
	}

	return []map[string]interface{}{element}, nil
}

func (s *Service) ListUserDatasets(ctx context.Context, email string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_datasets",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'list user datasets' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListUserAgents(ctx context.Context, email string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_agents",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'list user agents' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListUserChats(ctx context.Context, email string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_chats",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'list user chats' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListUserSearches(ctx context.Context, email string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_searches",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'list user searches' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListUserModels(ctx context.Context, email string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_models",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'list user models' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListUserFiles(ctx context.Context, email string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_files",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'list user files' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListResources() (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command": "list_resources",
		"error":   "'list resources for role' is not supported",
	}

	return result, nil
}

func (s *Service) GetSystemFingerprint() (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command": "get_system_fingerprint",
		"error":   "'get system fingerprint' is not supported",
	}

	return result, nil
}

func (s *Service) SetSystemLicense(license string) error {
	return errors.New("'set system license' is not supported")
}

func (s *Service) ShowSystemLicense(check bool) (map[string]interface{}, error) {
	var result map[string]interface{}
	if check {
		result = map[string]interface{}{
			"command": "check_system_license",
			"error":   "'check system license' is not supported",
		}

	} else {
		result = map[string]interface{}{
			"command": "show_system_license",
			"error":   "'show system license' is not supported",
		}
	}

	return result, nil
}

func (s *Service) UpdateSystemLicenseConfig(timeRecordSaveInterval, timeRecordTaskDuration int64) (map[string]interface{}, error) {
	result := map[string]interface{}{
		"command":                   "update_system_license_config",
		"time_record_save_interval": timeRecordSaveInterval,
		"time_record_task_duration": timeRecordTaskDuration,
		"error":                     "'update system license config' is not supported",
	}

	return result, nil
}

func (s *Service) GenerateUserAPIKey(ctx context.Context, username string) (map[string]interface{}, error) {

	user, err := s.enterpriseUser(ctx, username)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"command":  "create_user_api_key",
		"email":    user.Email,
		"nickname": user.Nickname,
		"error":    "'Create user API key' is not supported",
	}

	return result, nil
}

func (s *Service) ListUserAPIKeys(ctx context.Context, username string) ([]map[string]interface{}, error) {

	user, err := s.enterpriseUser(ctx, username)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_api_keys",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'List user API keys' is not supported",
		},
	}

	return result, nil
}

func (s *Service) DeleteUserAPIKey(ctx context.Context, username, key string) (map[string]interface{}, error) {

	user, err := s.enterpriseUser(ctx, username)
	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"command":  "delete_user_api_key",
		"email":    user.Email,
		"nickname": user.Nickname,
		"error":    "'Delete user API key' is not supported",
	}

	return result, nil
}

func (s *Service) ListUserProviders(ctx context.Context, email string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_providers",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'list user providers' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListUserProviderInstances(ctx context.Context, email, providerName string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":       "list_user_provider_instances",
			"email":         user.Email,
			"nickname":      user.Nickname,
			"provider_name": providerName,
			"error":         "'list user provider instances' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListUserProviderInstanceModels(ctx context.Context, email, providerName, instanceName string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":       "list_user_provider_instance_models",
			"email":         user.Email,
			"nickname":      user.Nickname,
			"provider_name": providerName,
			"instance_name": instanceName,
			"error":         "'list user provider instance models' is not supported",
		},
	}

	return result, nil
}

func (s *Service) ListUserDefaultModels(ctx context.Context, email string) ([]map[string]interface{}, error) {
	user, err := s.enterpriseUser(ctx, email)
	if err != nil {
		return nil, err
	}

	result := []map[string]interface{}{
		{
			"command":  "list_user_default_models",
			"email":    user.Email,
			"nickname": user.Nickname,
			"error":    "'list user default models' is not supported",
		},
	}

	return result, nil
}

// Role defaults are not tenant defaults. Never write a tenant model for a role.
var errEnterpriseModels = errors.New("model administration is not supported")

func (s *Service) ShowRoleDefaultModels(roleName string) ([]map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) SetRoleDefaultModel(roleName, modelID, modelType string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) ResetRoleDefaultModel(roleName, modelType string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) ListModelProviders(ctx context.Context, userID string, catalog *models.ProviderManager) ([]map[string]interface{}, common.ErrorCode, error) {
	return service.NewModelProviderServiceWithCatalog(catalog, nil).ListProvidersOfTenant(ctx, userID)
}

func (s *Service) AddModelProvider(userID, providerName string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) DeleteModelProviders(userID string, providerNames []string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) AddModelInstance(userID, providerName, instanceName string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) DeleteModelInstances(userID, providerName string, instances []string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) AddModels(userID, providerName, instanceName string, modelNames []string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) DeleteModels(userID, providerName, instanceName string, models []string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) ListModelInstances(userID, providerName string) ([]map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) ShowProviderInstance(userID, providerName, instanceName string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) ShowProviderInstanceBalance(userID, providerName, instanceName string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) CheckInstanceConnection(userID, providerName, instanceName string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) CheckProviderConnection(userID, providerName, region, apiKey, baseURL string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) AlterProviderInstance(userID, providerName, instanceName, newInstanceName, newAPIKey string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) ListInstanceModels(userID, providerName, instanceName string) ([]map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) EnableOrDisableModel(userID, providerName, instanceName, modelName, modelID, status string) (map[string]interface{}, error) {
	return nil, errEnterpriseModels
}

func (s *Service) ShowUsersPlanSummary() (map[string]any, error) {
	return nil, errors.New("user plan summary is not supported")
}

func (s *Service) ShowUsersPlanQuota(quota int) (map[string]any, error) {
	return nil, errors.New("user plan quota is not supported")
}

// UpdateServer records the heartbeat before returning the edition-specific response.
func UpdateServer(serverName string, status *common.BaseMessage) (common.ErrorCode, string) {
	GlobalServerStore.UpdateServerInfo(serverName, status)
	return CheckLicense()
}

// CheckLicense preserves the community heartbeat response. It does not
// grant access to enterprise features or verify an enterprise license.
func CheckLicense() (common.ErrorCode, string) { return common.CodeLicenseValid, "" }

// Operational logging does not provide a queryable enterprise audit store.
func (s *Service) ListLogs(ctx context.Context, userName string, days int) ([]map[string]any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return nil, errors.New("operation logs are not supported")
}

// The community server does not persist enterprise token reports. Returning
// an empty successful report would misrepresent unavailable data as zero use.
func (s *Service) GetTokenStats(ctx context.Context, userName, fromDate, toDate, granularity string) ([]map[string]any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return nil, errors.New("API token stats are not supported")
}

func (s *Service) GetTokenUsersStats(fromDate, toDate string, top int) ([]map[string]any, error) {
	return nil, errors.New("API token users stats are not supported")
}

func (s *Service) GetTokenStatsSummary(fromDate, toDate string) (map[string]any, error) {
	return nil, errors.New("API token stats summary is not supported")
}
