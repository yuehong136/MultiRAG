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
	"crypto/rand"
	"crypto/tls"
	"encoding/hex"

	"errors"
	"fmt"
	"maps"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/clickhouse"
	"multirag/internal/engine/elasticsearch"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/server"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/utility"
	"net/http"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	"go.uber.org/zap"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// Service errors
var (
	ErrInvalidToken          = errors.New("invalid token")
	ErrNotAdmin              = errors.New("user is not admin")
	ErrUserInactive          = errors.New("user is inactive")
	errExternalPasswordReset = errors.New("external-only users cannot reset a local password")
)

// Service admin service layer
type Service struct {
	modelCatalog         *service.ModelProviderService
	userDAO              *dao.UserDAO
	licenseDAO           *dao.LicenseDAO
	timeRecordDAO        *dao.TimeRecordDAO
	systemSettingsDAO    *dao.SystemSettingsDAO
	tenantDAO            *dao.TenantDAO
	userTenantDAO        *dao.UserTenantDAO
	tenantLLMDAO         *dao.TenantLLMDAO
	fileDAO              *dao.FileDAO
	documentDAO          *dao.DocumentDAO
	ingestionTaskService *service.IngestionTaskService
	taskDAO              *dao.TaskDAO
	kbDAO                *dao.KnowledgebaseDAO
	canvasDAO            *dao.UserCanvasDAO
	chatDAO              *dao.ChatDAO
	chatSessionDAO       *dao.ChatSessionDAO
	apiTokenDAO          *dao.APITokenDAO
	api4ConvDAO          *dao.API4ConversationDAO
}

// NewService create admin service
func NewService() *Service {
	return &Service{
		userDAO:              dao.NewUserDAO(),
		licenseDAO:           dao.NewLicenseDAO(),
		timeRecordDAO:        dao.NewTimeRecordDAO(),
		systemSettingsDAO:    dao.NewSystemSettingsDAO(),
		tenantDAO:            dao.NewTenantDAO(),
		userTenantDAO:        dao.NewUserTenantDAO(),
		tenantLLMDAO:         dao.NewTenantLLMDAO(),
		fileDAO:              dao.NewFileDAO(),
		documentDAO:          dao.NewDocumentDAO(),
		ingestionTaskService: service.NewIngestionTaskService(),
		taskDAO:              dao.NewTaskDAO(),
		kbDAO:                dao.NewKnowledgebaseDAO(),
		canvasDAO:            dao.NewUserCanvasDAO(),
		chatDAO:              dao.NewChatDAO(),
		chatSessionDAO:       dao.NewChatSessionDAO(),
		apiTokenDAO:          dao.NewAPITokenDAO(),
		api4ConvDAO:          dao.NewAPI4ConversationDAO(),
	}
}

// Logout user logout
func (s *Service) Logout(ctx context.Context, user interface{}) error {
	// Invalidate token by setting it to INVALID_ prefix
	if u, ok := user.(*entity.User); ok {
		invalidToken := "INVALID_" + generateRandomHex(16)
		return s.userDAO.UpdateAccessToken(ctx, dao.DB, u, invalidToken)
	}
	return nil
}

// ListTasks lists ingestion task summaries without document contents or logs.
func (s *Service) ListTasks(ctx context.Context) ([]map[string]interface{}, error) {
	tasks, err := s.taskDAO.GetAllTasks(ctx, dao.DB)
	if err != nil {
		return nil, err
	}
	result := make([]map[string]interface{}, 0, len(tasks))
	for _, task := range tasks {
		chunkCount := 0
		if task.ChunkIDs != nil {
			chunkCount = len(strings.Fields(*task.ChunkIDs))
		}
		result = append(result, map[string]interface{}{
			"id": task.ID, "task_type": task.TaskType, "document_id": task.DocID,
			"chunk_count": chunkCount, "from_page": task.FromPage, "to_page": task.ToPage,
			"priority": task.Priority, "duration": task.ProcessDuration, "progress": task.Progress,
			"retry_count": task.RetryCount, "digest": task.Digest,
		})
	}
	return result, nil
}

// GetUserByToken get user by access token
func (s *Service) GetUserByToken(ctx context.Context, token string) (*entity.User, error) {
	user, err := s.userDAO.GetByAccessToken(ctx, dao.DB, token)
	if err != nil {
		return nil, ErrInvalidToken
	}

	if user.IsSuperuser == nil || !*user.IsSuperuser {
		return nil, ErrNotAdmin
	}

	if !user.IsActive {
		return nil, fmt.Errorf("user inactive")
	}

	return user, nil
}

// generateRandomHex generate random hex string
func generateRandomHex(n int) string {
	bytes := make([]byte, n)
	rand.Read(bytes)
	return hex.EncodeToString(bytes)
}

// ListUsers list all users
func (s *Service) ListUsers(ctx context.Context, filter dao.UserListFilter) ([]map[string]interface{}, error) {
	users, err := s.userDAO.List(ctx, dao.DB, filter)
	if err != nil {
		return nil, err
	}

	result := make([]map[string]interface{}, 0, len(users))
	for _, user := range users {
		result = append(result, map[string]interface{}{
			"email":        user.Email,
			"nickname":     user.Nickname,
			"create_date":  user.CreateTime,
			"is_active":    user.IsActive,
			"is_superuser": user.IsSuperuser,
		})
	}
	return result, nil
}

// CreateUser create a new user
// Parameters:
//   - username: email address of the user
//   - password: encrypted password (base64 encoded RSA encrypted)
//   - role: user role ("user" or "admin")
//
// Returns:
//   - map[string]interface{}: user information without password
//   - error: error message
func (s *Service) CreateUser(ctx context.Context, username, password, role string) (map[string]interface{}, error) {
	emailRegex := regexp.MustCompile(`^[\w\._-]+@([\w_-]+\.)+[\w-]{2,}$`)
	if !emailRegex.MatchString(username) {
		return nil, fmt.Errorf("Invalid email address: %s!", username)
	}

	existUser, _ := s.userDAO.GetByEmail(ctx, dao.DB, username)
	if existUser != nil {
		return nil, fmt.Errorf("User '%s' already exists", username)
	}

	decryptedPassword, err := common.DecryptPassword(password)
	if err != nil {
		return nil, fmt.Errorf("failed to decrypt password: %w", err)
	}

	hashedPassword, err := common.HashPassword(decryptedPassword)
	if err != nil {
		return nil, fmt.Errorf("failed to hash password: %w", err)
	}

	userID := utility.GenerateToken()
	accessToken := utility.GenerateToken()
	status := "1"
	loginChannel := "password"
	isSuperuser := role == "admin"

	user := &entity.User{
		ID:              userID,
		AccessToken:     &accessToken,
		Email:           username,
		Nickname:        "",
		Password:        &hashedPassword,
		Status:          &status,
		IsActive:        true,
		IsAuthenticated: true,
		IsAnonymous:     false,
		LoginChannel:    &loginChannel,
		IsSuperuser:     &isSuperuser,
	}

	// Start transaction for creating user and related data
	tx := dao.DB.WithContext(ctx).Begin()
	if tx.Error != nil {
		return nil, fmt.Errorf("failed to begin transaction: %w", tx.Error)
	}

	// Rollback helper function
	rollbackTx := func() {
		if rbErr := tx.Rollback(); rbErr.Error != nil {
			common.Error("failed to rollback transaction", rbErr.Error)
		}
	}

	// 1. Create user
	if err := tx.Create(user).Error; err != nil {
		rollbackTx()
		return nil, fmt.Errorf("failed to create user: %w", err)
	}

	// 2. Create tenant (tenant_id = user_id)
	// tenant name = nickname + "'s Kingdom" (same as Python)
	tenantName := user.Nickname + "'s Kingdom"

	// Get default model IDs from config
	cfg := server.GetConfig()
	chatModel := ""
	embeddingModel := ""
	asrModel := ""
	vlmModel := ""
	rerankModel := ""
	parserIDs := "naive:General,qa:Q&A,resume:Resume,manual:Manual,table:Table,paper:Paper,book:Book,laws:Laws,presentation:Presentation,picture:Picture,one:One,audio:Audio,email:Email"

	if cfg != nil {
		chatModel = cfg.UserDefaultLLM().DefaultModels.ChatModel.Name
		embeddingModel = cfg.UserDefaultLLM().DefaultModels.EmbeddingModel.Name
		asrModel = cfg.UserDefaultLLM().DefaultModels.ASRModel.Name
		vlmModel = cfg.UserDefaultLLM().DefaultModels.Image2TextModel.Name
		rerankModel = cfg.UserDefaultLLM().DefaultModels.RerankModel.Name
	}

	tenantStatus := "1"
	tenant := &entity.Tenant{
		ID:        userID,
		Name:      &tenantName,
		LLMID:     chatModel,
		EmbdID:    embeddingModel,
		ASRID:     asrModel,
		Img2TxtID: vlmModel,
		RerankID:  rerankModel,
		ParserIDs: parserIDs,
		Credit:    512,
		Status:    &tenantStatus,
	}
	if err := tx.Create(tenant).Error; err != nil {
		rollbackTx()
		return nil, fmt.Errorf("failed to create tenant: %w", err)
	}

	// 3. Create user-tenant relation
	userTenantStatus := "1"
	userTenant := &entity.UserTenant{
		ID:        utility.GenerateToken(),
		UserID:    userID,
		TenantID:  userID,
		Role:      "owner",
		InvitedBy: userID,
		Status:    &userTenantStatus,
	}
	if err := tx.Create(userTenant).Error; err != nil {
		rollbackTx()
		return nil, fmt.Errorf("failed to create user-tenant relation: %w", err)
	}

	// Registration and admin creation use the same current catalog and transaction.
	if cfg != nil {
		if err := service.InitializeAdminTenantModels(tx, tenant, cfg.UserDefaultLLM().DefaultModels); err != nil {
			rollbackTx()
			return nil, fmt.Errorf("failed to initialize tenant models: %w", err)
		}
	}

	// 5. Create root file folder
	fileID := utility.GenerateToken()
	fileLocation := ""
	file := &entity.File{
		ID:        fileID,
		ParentID:  fileID,
		TenantID:  userID,
		CreatedBy: userID,
		Name:      "/",
		Type:      "folder",
		Size:      0,
		Location:  &fileLocation,
	}
	if err := tx.Create(file).Error; err != nil {
		rollbackTx()
		return nil, fmt.Errorf("failed to create root file folder: %w", err)
	}

	// Commit transaction
	if err := tx.Commit().Error; err != nil {
		return nil, fmt.Errorf("failed to commit transaction: %w", err)
	}

	common.Info("Create user success with tenant and related data", zap.String("username", username))

	return map[string]interface{}{
		"id":           user.ID,
		"email":        user.Email,
		"nickname":     user.Nickname,
		"is_active":    user.IsActive,
		"is_superuser": isSuperuser,
		"create_date":  user.CreateDate,
	}, nil
}

func (s *Service) GetUserDetails(username string) (map[string]interface{}, error) {
	// Query user by email/username
	var user entity.User
	err := dao.DB.Where("email = ?", username).First(&user).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrUserNotFound
	}
	if err != nil {
		return nil, err
	}

	return map[string]interface{}{
		"id":           user.ID,
		"email":        user.Email,
		"nickname":     user.Nickname,
		"is_superuser": user.IsSuperuser,
		"is_active":    user.IsActive,
		"create_time":  user.CreateTime,
		"update_time":  user.UpdateTime,
	}, nil
}

// DeleteUserResult
type DeleteUserResult struct {
	Username        string   `json:"username"`
	TenantLLMCount  int      `json:"tenant_llm_count"`
	LangfuseCount   int      `json:"langfuse_count"`
	MetadataTable   string   `json:"metadata_table"`
	TenantCount     int      `json:"tenant_count"`
	UserTenantCount int      `json:"user_tenant_count"`
	UserCount       int      `json:"user_count"`
	DeletedDetails  []string `json:"deleted_details"`
}

// DeleteUser delete user with cascade delete of all related data
// Parameters:
//   - username: email address of the user to delete
//
// Returns:
//   - *DeleteUserResult
//   - error: error message
func (s *Service) DeleteUser(ctx context.Context, username string) (*DeleteUserResult, error) {
	result := &DeleteUserResult{
		Username:       username,
		DeletedDetails: []string{fmt.Sprintf("Drop user: %s", username)},
	}
	userList, err := s.userDAO.ListByEmail(ctx, dao.DB, username)
	if err != nil || len(userList) == 0 {
		return nil, fmt.Errorf("User '%s' not found", username)
	}

	if len(userList) > 1 {
		return nil, fmt.Errorf("Exist more than 1 user: %s!", username)
	}

	user := userList[0]

	// Check if user is active - cannot delete active users
	if user.IsActive {
		return nil, fmt.Errorf("User '%s' is active and can't be deleted. Please deactivate the user first", username)
	}

	// Check if user is superuser - cannot delete admin accounts
	if user.IsSuperuser != nil && *user.IsSuperuser {
		return nil, fmt.Errorf("Cannot delete admin account")
	}

	// Start transaction for cascade delete
	tx := dao.DB.WithContext(ctx).Begin()
	if tx.Error != nil {
		return nil, fmt.Errorf("failed to begin transaction: %w", tx.Error)
	}
	defer func() { _ = tx.Rollback().Error }()

	// Rollback helper function
	rollbackTx := func() {
		if rbErr := tx.Rollback(); rbErr.Error != nil {
			common.Error("failed to rollback transaction", rbErr.Error)
		}
	}
	// Fence deactivation/reactivation and modern provider creation with fresh
	// ownership. Provider writers acquire Tenant before creating their rows;
	// instance/model writers already acquire Provider/Instance respectively.
	var lockedUser entity.User
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND email = ?", user.ID, username).Take(&lockedUser).Error; err != nil {
		return nil, errors.New("user unavailable during deletion")
	}
	if lockedUser.IsActive {
		return nil, fmt.Errorf("User '%s' is active and can't be deleted. Please deactivate the user first", username)
	}
	if lockedUser.IsSuperuser != nil && *lockedUser.IsSuperuser {
		return nil, errors.New("Cannot delete admin account")
	}
	user = &lockedUser
	var tenants []entity.UserTenant
	if err := tx.Where("user_id = ?", user.ID).Find(&tenants).Error; err != nil {
		return nil, errors.New("failed to read user tenant ownership")
	}
	var ownedTenantID string
	ownedTenantIDs := []string{}
	seenTenants := map[string]bool{}
	for _, relation := range tenants {
		if relation.Role != "owner" {
			continue
		}
		if relation.TenantID == "" {
			return nil, errors.New("invalid tenant ownership")
		}
		if ownedTenantID == "" {
			ownedTenantID = relation.TenantID
		}
		if !seenTenants[relation.TenantID] {
			ownedTenantIDs = append(ownedTenantIDs, relation.TenantID)
			seenTenants[relation.TenantID] = true
		}
	}
	sort.Strings(ownedTenantIDs)
	if len(ownedTenantIDs) > 0 {
		var lockedTenants []entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id IN ?", ownedTenantIDs).Order("id").Find(&lockedTenants).Error; err != nil {
			return nil, errors.New("failed to lock owned tenants")
		}
		if err := deleteOwnedTenantModelRows(tx, ownedTenantIDs); err != nil {
			return nil, &adminModelCleanupError{cause: err}
		}
	}

	result.DeletedDetails = append(result.DeletedDetails, "Start to delete owned tenant.")
	// Delete owned tenant data
	if ownedTenantID != "" {
		// 1. Get knowledge base IDs
		kbIDs, err := s.kbDAO.GetKBIDsByTenantIDSimple(ctx, tx, ownedTenantID)
		if err != nil {
			return nil, fmt.Errorf("load knowledge bases for deletion: %w", err)
		}

		if len(kbIDs) > 0 {
			// 2. Get document IDs
			docIDs, err := s.documentDAO.GetAllDocIDsByKBIDs(ctx, tx, kbIDs)
			if err != nil {
				return nil, fmt.Errorf("load documents for deletion: %w", err)
			}

			// 3. Delete tasks by document IDs
			if len(docIDs) > 0 {
				docIDList := make([]string, len(docIDs))
				for i, d := range docIDs {
					docIDList[i] = d["id"]
				}
				if delErr := tx.Unscoped().Where("doc_id IN ?", docIDList).Delete(&entity.Task{}); delErr.Error != nil {
					common.Warn("failed to delete tasks", zap.Error(delErr.Error))
				}
			}

			// 4. Delete documents
			if delErr := tx.Unscoped().Where("kb_id IN ?", kbIDs).Delete(&entity.Document{}); delErr.Error != nil {
				common.Warn("failed to delete documents", zap.Error(delErr.Error))
			}

			// 5. Delete knowledge bases
			if delErr := tx.Unscoped().Where("id IN ?", kbIDs).Delete(&entity.Knowledgebase{}); delErr.Error != nil {
				common.Warn("failed to delete knowledge bases", zap.Error(delErr.Error))
			}
		}

		// 6. Delete files
		if delErr := tx.Unscoped().Where("tenant_id = ?", ownedTenantID).Delete(&entity.File{}); delErr.Error != nil {
			common.Warn("failed to delete files", zap.Error(delErr.Error))
		}

		// 7. Delete user canvas (agents)
		if delErr := tx.Unscoped().Where("user_id = ?", ownedTenantID).Delete(&entity.UserCanvas{}); delErr.Error != nil {
			common.Warn("failed to delete user canvas", zap.Error(delErr.Error))
		}

		// 8. Get dialog IDs
		var dialogIDs []string
		if pluckErr := tx.Model(&entity.Chat{}).Where("tenant_id = ?", ownedTenantID).Pluck("id", &dialogIDs); pluckErr.Error != nil {
			common.Warn("failed to get dialog IDs", zap.Error(pluckErr.Error))
		}

		// 9. Delete chat sessions
		if len(dialogIDs) > 0 {
			if delErr := tx.Unscoped().Where("dialog_id IN ?", dialogIDs).Delete(&entity.ChatSession{}); delErr.Error != nil {
				common.Warn("failed to delete chat sessions", zap.Error(delErr.Error))
			}
		}

		// 10. Delete chats/dialogs
		if delErr := tx.Unscoped().Where("tenant_id = ?", ownedTenantID).Delete(&entity.Chat{}); delErr.Error != nil {
			common.Warn("failed to delete chats", zap.Error(delErr.Error))
		}

		// 11. Delete API tokens
		if delErr := tx.Unscoped().Where("tenant_id = ?", ownedTenantID).Delete(&entity.APIToken{}); delErr.Error != nil {
			common.Warn("failed to delete API tokens", zap.Error(delErr.Error))
		}

		// 12. Delete API4Conversations
		if len(dialogIDs) > 0 {
			if delErr := tx.Unscoped().Where("dialog_id IN ?", dialogIDs).Delete(&entity.API4Conversation{}); delErr.Error != nil {
				common.Warn("failed to delete API4Conversations", zap.Error(delErr.Error))
			}
		}

		var tenantLLMCount int64
		tx.Model(&entity.TenantLLM{}).Where("tenant_id = ?", ownedTenantID).Count(&tenantLLMCount)
		result.TenantLLMCount = int(tenantLLMCount)
		result.DeletedDetails = append(result.DeletedDetails, fmt.Sprintf("- Deleted %d tenant-LLM records.", tenantLLMCount))

		result.LangfuseCount = 0
		result.DeletedDetails = append(result.DeletedDetails, fmt.Sprintf("- Deleted %d langfuse records.", result.LangfuseCount))

		metadataTableName := fmt.Sprintf("multirag_doc_meta_%s", ownedTenantID[:32])
		result.MetadataTable = metadataTableName
		result.DeletedDetails = append(result.DeletedDetails, fmt.Sprintf("- Deleted metadata table %s.", metadataTableName))

		// 13. Delete tenant LLM configurations
		if delErr := tx.Unscoped().Where("tenant_id = ?", ownedTenantID).Delete(&entity.TenantLLM{}); delErr.Error != nil {
			common.Warn("failed to delete tenant LLM", zap.Error(delErr.Error))
		}

		var tenantCount int64
		tx.Model(&entity.Tenant{}).Where("id = ?", ownedTenantID).Count(&tenantCount)
		result.TenantCount = int(tenantCount)
		// 14. Delete tenant
		if delErr := tx.Unscoped().Where("id = ?", ownedTenantID).Delete(&entity.Tenant{}); delErr.Error != nil {
			common.Warn("failed to delete tenant", zap.Error(delErr.Error))
		}
		result.DeletedDetails = append(result.DeletedDetails, fmt.Sprintf("- Deleted %d tenant.", result.TenantCount))
	}

	var userTenantCount int64
	tx.Model(&entity.UserTenant{}).Where("user_id = ?", user.ID).Count(&userTenantCount)
	result.UserTenantCount = int(userTenantCount)

	// 15. Delete user-tenant relations
	if delErr := tx.Unscoped().Where("user_id = ?", user.ID).Delete(&entity.UserTenant{}); delErr.Error != nil {
		common.Warn("failed to delete user-tenant relations", zap.Error(delErr.Error))
	}
	result.DeletedDetails = append(result.DeletedDetails, fmt.Sprintf("- Deleted %d user-tenant records.", result.UserTenantCount))

	result.UserCount = 1
	// 16. Finally, hard delete user
	if delErr := tx.Unscoped().Where("id = ?", user.ID).Delete(&entity.User{}); delErr.Error != nil {
		rollbackTx()
		return nil, fmt.Errorf("failed to delete user: %w", delErr.Error)
	}
	result.DeletedDetails = append(result.DeletedDetails, fmt.Sprintf("- Deleted %d user.", result.UserCount))

	// Commit transaction
	if commitErr := tx.Commit(); commitErr.Error != nil {
		return nil, fmt.Errorf("failed to commit transaction: %w", commitErr.Error)
	}

	result.DeletedDetails = append(result.DeletedDetails, "Delete done!")

	common.Info("Delete user success with all related data", zap.String("username", username))

	return result, nil
}

type adminModelCleanupError struct{ cause error }

func (e *adminModelCleanupError) Error() string {
	return "failed to delete owned tenant model configuration"
}
func (e *adminModelCleanupError) Unwrap() error { return e.cause }

// Groups have no tenant column. Only mappings owned through the tenant's
// providers are removed; a group shared with any surviving mapping is retained.
func deleteOwnedTenantModelRows(tx *gorm.DB, tenantIDs []string) error {
	if len(tenantIDs) == 0 {
		return nil
	}
	var providers []entity.TenantModelProvider
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("tenant_id IN ?", tenantIDs).Order("id").Find(&providers).Error; err != nil {
		return err
	}
	providerIDs := make([]string, 0, len(providers))
	for _, provider := range providers {
		providerIDs = append(providerIDs, provider.ID)
	}
	if len(providerIDs) == 0 {
		return nil
	}
	var instances []entity.TenantModelInstance
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("provider_id IN ?", providerIDs).Order("id").Find(&instances).Error; err != nil {
		return err
	}
	var models []entity.TenantModel
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("provider_id IN ?", providerIDs).Order("id").Find(&models).Error; err != nil {
		return err
	}
	var groupIDs []string
	if err := tx.Model(&entity.TenantModelGroupMapping{}).Where("provider_id IN ?", providerIDs).Distinct("group_id").Order("group_id").Pluck("group_id", &groupIDs).Error; err != nil {
		return err
	}
	groupExists := map[string]bool{}
	if len(groupIDs) > 0 {
		var groups []entity.TenantModelGroup
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id IN ?", groupIDs).Order("id").Find(&groups).Error; err != nil {
			return err
		}
		for _, group := range groups {
			groupExists[group.ID] = true
		}
	}
	var mappings []entity.TenantModelGroupMapping
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("provider_id IN ?", providerIDs).Order("group_id,provider_id,instance_id,model_id").Find(&mappings).Error; err != nil {
		return err
	}
	mappingDelete := tx.Where("provider_id IN ?", providerIDs).Delete(&entity.TenantModelGroupMapping{})
	if mappingDelete.Error != nil {
		return mappingDelete.Error
	}
	if mappingDelete.RowsAffected != int64(len(mappings)) {
		return errors.New("owned model mapping deletion was not confirmed")
	}
	for _, id := range groupIDs {
		var remaining int64
		if err := tx.Model(&entity.TenantModelGroupMapping{}).Where("group_id = ?", id).Count(&remaining).Error; err != nil {
			return err
		}
		if remaining == 0 {
			deleted := tx.Where("id = ?", id).Delete(&entity.TenantModelGroup{})
			if deleted.Error != nil {
				return deleted.Error
			}
			if groupExists[id] && deleted.RowsAffected != 1 {
				return errors.New("owned model group deletion was not confirmed")
			}
		}
	}
	for _, target := range []struct {
		model any
		count int
	}{{&entity.TenantModel{}, len(models)}, {&entity.TenantModelInstance{}, len(instances)}} {
		deleted := tx.Where("provider_id IN ?", providerIDs).Delete(target.model)
		if deleted.Error != nil {
			return deleted.Error
		}
		if deleted.RowsAffected != int64(target.count) {
			return errors.New("owned model credential deletion was not confirmed")
		}
	}
	deleted := tx.Where("id IN ? AND tenant_id IN ?", providerIDs, tenantIDs).Delete(&entity.TenantModelProvider{})
	if deleted.Error != nil {
		return deleted.Error
	}
	if deleted.RowsAffected != int64(len(providers)) {
		return errors.New("owned model provider deletion was not confirmed")
	}
	return nil
}

// ChangePassword change user password
// Parameters:
//   - username: email address of the user
//   - newPassword: new encrypted password (base64 encoded RSA encrypted)
//
// Returns:
//   - error: error message
func (s *Service) ChangePassword(ctx context.Context, username, newPassword string) error {
	userList, err := s.userDAO.ListByEmail(ctx, dao.DB, username)
	if err != nil || len(userList) == 0 {
		return fmt.Errorf("User '%s' not found", username)
	}

	if len(userList) > 1 {
		return fmt.Errorf("Exist more than 1 user: %s!", username)
	}

	user := userList[0]
	if user.AccountKind == "external" {
		return errExternalPasswordReset
	}

	decryptedPassword, err := common.DecryptPassword(newPassword)
	if err != nil {
		return fmt.Errorf("failed to decrypt password: %w", err)
	}

	if user.Password != nil && common.VerifyPassword(decryptedPassword, *user.Password) {
		return nil
	}

	hashedPassword, err := common.HashPassword(decryptedPassword)
	if err != nil {
		return fmt.Errorf("failed to hash password: %w", err)
	}

	result := dao.DB.WithContext(ctx).Model(&entity.User{}).Where("id = ? AND account_kind <> ?", user.ID, "external").Updates(map[string]any{"password": hashedPassword, "access_token": "INVALID_" + utility.GenerateToken()})
	if result.Error != nil || result.RowsAffected != 1 {
		return fmt.Errorf("unable to update password")
	}

	return nil
}

// UpdateUserActivateStatus update user activate status
// Parameters:
//   - username: email address of the user
//   - isActive: true to activate, false to deactivate
//
// Returns:
//   - error: error message
func (s *Service) UpdateUserActivateStatus(ctx context.Context, username string, isActive bool) error {
	userList, err := s.userDAO.ListByEmail(ctx, dao.DB, username)
	if err != nil || len(userList) == 0 {
		return fmt.Errorf("User '%s' not found", username)
	}

	if len(userList) > 1 {
		return fmt.Errorf("Exist more than 1 user: %s!", username)
	}

	user := userList[0]

	if user.IsActive == isActive {
		return nil
	}

	user.IsActive = isActive

	if err := s.userDAO.Update(ctx, dao.DB, user); err != nil {
		return fmt.Errorf("failed to update user: %w", err)
	}

	return nil
}

// GrantAdmin grant admin privileges
// Parameters:
//   - username: email address of the user
//
// Returns:
//   - error: error message
func (s *Service) GrantAdmin(ctx context.Context, username string) error {
	userList, err := s.userDAO.ListByEmail(ctx, dao.DB, username)
	if err != nil || len(userList) == 0 {
		return fmt.Errorf("User '%s' not found", username)
	}

	if len(userList) > 1 {
		return fmt.Errorf("Exist more than 1 user: %s!", username)
	}

	user := userList[0]

	if user.IsSuperuser != nil && *user.IsSuperuser {
		return nil
	}

	isSuperuser := true
	user.IsSuperuser = &isSuperuser

	if err := s.userDAO.Update(ctx, dao.DB, user); err != nil {
		return fmt.Errorf("failed to update user: %w", err)
	}

	return nil
}

// RevokeAdmin revoke admin privileges
// Parameters:
//   - username: email address of the user
//
// Returns:
//   - error: error message
func (s *Service) RevokeAdmin(ctx context.Context, username string) error {
	userList, err := s.userDAO.ListByEmail(ctx, dao.DB, username)
	if err != nil || len(userList) == 0 {
		return fmt.Errorf("User '%s' not found", username)
	}

	if len(userList) > 1 {
		return fmt.Errorf("Exist more than 1 user: %s!", username)
	}

	user := userList[0]

	if user.IsSuperuser == nil || !*user.IsSuperuser {
		return nil
	}

	isSuperuser := false
	user.IsSuperuser = &isSuperuser

	if err := s.userDAO.Update(ctx, dao.DB, user); err != nil {
		return fmt.Errorf("failed to update user: %w", err)
	}

	return nil
}

// API Token methods

// ListUserAPITokens get user API tokens
func (s *Service) ListUserAPITokens(ctx context.Context, username string) ([]map[string]interface{}, error) {
	// 1. Get user details
	user, err := s.userDAO.GetByEmail(ctx, dao.DB, username)
	if err != nil {
		return nil, fmt.Errorf("user not found: %w", err)
	}

	// 2. Get user's tenants
	userTenants, err := s.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, user.ID, "owner")
	if err != nil || len(userTenants) != 1 {
		return nil, fmt.Errorf("tenant not found")
	}

	tenantID := userTenants[0].TenantID

	// 3. Get API tokens by tenant ID
	tokens, err := s.apiTokenDAO.GetByTenantID(ctx, dao.DB, tenantID)
	if err != nil {
		return nil, fmt.Errorf("failed to get API tokens: %w", err)
	}

	// 4. Convert to map slice
	result := make([]map[string]interface{}, 0, len(tokens))
	for _, token := range tokens {
		result = append(result, map[string]interface{}{
			"tenant_id":   token.TenantID,
			"token":       token.Token,
			"beta":        token.Beta,
			"dialog_id":   token.DialogID,
			"source":      token.Source,
			"create_time": token.CreateTime,
			"create_date": token.CreateDate,
			"update_time": token.UpdateTime,
			"update_date": token.UpdateDate,
		})
	}

	return result, nil
}

// GenerateUserAPIToken generate API token for user
func (s *Service) GenerateUserAPIToken(ctx context.Context, username string) (map[string]interface{}, error) {
	// 1. Get user details
	user, err := s.userDAO.GetByEmail(ctx, dao.DB, username)
	if err != nil {
		return nil, fmt.Errorf("user not found: %w", err)
	}

	// 2. Get user's tenants
	userTenants, err := s.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, user.ID, "owner")
	if err != nil || len(userTenants) != 1 {
		return nil, fmt.Errorf("tenant not found")
	}

	tenantID := userTenants[0].TenantID

	// 3. Generate API token
	key := utility.GenerateAPIToken()
	beta := utility.GenerateBetaAPIToken()

	apiToken := &entity.APIToken{
		TenantID: tenantID,
		Token:    key,
		Beta:     &beta,
	}

	// 4. Save API token
	if err := s.apiTokenDAO.Create(ctx, dao.DB, apiToken); err != nil {
		return nil, fmt.Errorf("failed to generate API token: %w", err)
	}

	return map[string]interface{}{
		"tenant_id":   tenantID,
		"token":       key,
		"beta":        beta,
		"create_time": apiToken.CreateTime,
		"create_date": apiToken.CreateDate,
		"update_time": apiToken.UpdateTime,
		"update_date": apiToken.UpdateDate,
	}, nil
}

// DeleteUserAPIToken delete user API token
func (s *Service) DeleteUserAPIToken(ctx context.Context, username, key string) error {
	// 1. Get user details
	user, err := s.userDAO.GetByEmail(ctx, dao.DB, username)
	if err != nil {
		return fmt.Errorf("user not found: %w", err)
	}

	// 2. Get user's tenants
	userTenants, err := s.userTenantDAO.GetByUserIDAndRole(ctx, dao.DB, user.ID, "owner")
	if err != nil || len(userTenants) != 1 {
		return fmt.Errorf("tenant not found")
	}

	tenantID := userTenants[0].TenantID

	// 3. Delete API token
	rowsAffected, err := s.apiTokenDAO.DeleteByTenantIDAndToken(ctx, dao.DB, tenantID, key)
	if err != nil {
		return fmt.Errorf("failed to delete API token: %w", err)
	}

	if rowsAffected == 0 {
		return fmt.Errorf("API token not found or could not be deleted")
	}

	return nil
}

// visibleServiceConfigs assigns the same public IDs for list and detail.
// Runtime heartbeats replace the static API and executor placeholders.
func visibleServiceConfigs(configs []map[string]any) []map[string]any {
	current := serverconfig.StorageMinio
	if cfg := server.GetConfig(); cfg != nil && cfg.StorageEngine().Type != "" {
		current = cfg.StorageEngine().Type
	}
	return selectedServiceConfigs(configs, current)
}

func selectedServiceConfigs(configs []map[string]any, active serverconfig.StorageType) []map[string]any {
	result := make([]map[string]any, 0, len(configs))
	for _, config := range configs {
		if config["service_type"] == "file_store" {
			extra, _ := config["extra"].(map[string]any)
			if extra["store_type"] != string(active) {
				continue
			}
		}
		switch config["service_type"] {
		case "cache", "message_queue", "meta_data", "retrieval", "file_store", "olap", "tracing":
			item := maps.Clone(config)
			item["id"] = len(result)
			result = append(result, item)
		}
	}
	return result
}

func (s *Service) ListServices(ctx context.Context) ([]map[string]interface{}, error) {
	rows, err := server.GetAllConfigs()
	if err != nil {
		return nil, err
	}
	result := visibleServiceConfigs(rows)
	for i, config := range result {
		detail, err := s.GetServiceDetails(ctx, config)
		config["status"] = "timeout"
		if err == nil && detail["status"] != nil {
			config["status"] = detail["status"]
		}
		result[i] = publicServiceConfig(config)
	}
	return append(result, heartbeatServices(len(result))...), nil
}

func (s *Service) GetServicesByType(ctx context.Context, serviceType string) ([]map[string]interface{}, error) {
	all, err := s.ListServices(ctx)
	if err != nil {
		return nil, err
	}
	result := make([]map[string]any, 0)
	for _, item := range all {
		if fmt.Sprint(item["service_type"]) == serviceType {
			result = append(result, item)
		}
	}
	return result, nil
}

// GetServiceDetails get service details
func (s *Service) GetServiceDetails(ctx context.Context, configDict map[string]interface{}) (map[string]interface{}, error) {
	serviceType, _ := configDict["service_type"].(string)
	name, _ := configDict["name"].(string)

	// Call detail function based on service type
	switch serviceType {
	case "tracing":
		cfg := server.GetConfig()
		status := "unknown"
		if cfg != nil && cfg.OTel().Enabled {
			status = "timeout"
			if server.TracingAlive(context.Background(), cfg.OTel()) {
				status = "alive"
			}
		}
		return map[string]any{"service_name": name, "status": status}, nil
	case "olap":
		return s.checkOlapAlive(name)
	case "meta_data":
		return s.getMySQLStatus(name)
	case "cache":
		if name == "redis" {
			return s.getRedisInfo(ctx, name)
		}
		return map[string]any{"service_name": name, "status": "unknown", "message": "Unsupported cache"}, nil
	case "message_queue":
		switch name {
		case "nats":
			queue := engine.GetMessageQueueEngine()
			if queue == nil {
				return map[string]any{"service_name": name, "status": "unknown", "message": "Message queue engine not initialized"}, nil
			}
			return map[string]any{"service_name": name, "status": queue.CheckStatus()}, nil
		default:
			return map[string]any{"service_name": name, "status": "unknown", "message": "Unsupported message queue"}, nil
		}
	case "retrieval":
		// Check the extra.retrieval_type to determine which retrieval service
		if extra, ok := configDict["extra"].(map[string]interface{}); ok {
			if retrievalType, ok := extra["retrieval_type"].(string); ok {
				if retrievalType == "infinity" {
					return s.getInfinityStatus(name)
				}
			}
		}
		return s.getESClusterStats(name)
	case "multirag_server":
		return s.checkMultiRAGServerAlive(name)
	case "file_store":
		switch name {
		case "s3":
			status := "timeout"
			if store, ok := storage.GetStorageFactory().GetStorage().(*storage.S3Storage); ok && configDict["host"] != "-" {
				probe, cancel := context.WithTimeout(ctx, server.DefaultConnectTimeout)
				defer cancel()
				if store.Probe(probe) {
					status = "alive"
				}
			}
			return map[string]any{"service_name": name, "status": status}, nil
		case "minio":
			return s.checkMinioAlive(name)
		default:
			return map[string]any{"service_name": name, "status": "unknown"}, nil
		}
	default:
		return map[string]interface{}{
			"service_name": name,
			"status":       "unknown",
			"message":      "Service type not supported",
		}, nil
	}
}

// getMySQLStatus gets MySQL service status
func (s *Service) getMySQLStatus(name string) (map[string]interface{}, error) {
	startTime := time.Now()

	// Check basic connectivity with SELECT 1
	sqlDB, err := dao.DB.DB()
	if err != nil {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"elapsed":      fmt.Sprintf("%.1d", time.Since(startTime).Milliseconds()),
			"message":      err.Error(),
		}, nil
	}

	// Execute SELECT 1 to check connectivity
	_, err = sqlDB.Exec("SELECT 1")
	if err != nil {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"elapsed":      fmt.Sprintf("%.1d", time.Since(startTime).Milliseconds()),
			"message":      err.Error(),
		}, nil
	}

	return map[string]interface{}{
		"service_name": name,
		"status":       "alive",
		"elapsed":      fmt.Sprintf("%.1d", time.Since(startTime).Milliseconds()),
		"message":      "MySQL connection successful",
	}, nil
}

// getRedisInfo gets Redis service info
func (s *Service) getRedisInfo(ctx context.Context, name string) (map[string]interface{}, error) {
	startTime := time.Now()

	redisClient := redisengine.Get()
	if redisClient == nil {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"elapsed":      fmt.Sprintf("%.1d", time.Since(startTime).Milliseconds()),
			"error":        "Redis client not initialized",
		}, nil
	}

	// Check health
	if !redisClient.Health(ctx) {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"elapsed":      fmt.Sprintf("%.1d", time.Since(startTime).Milliseconds()),
			"error":        "Redis health check failed",
		}, nil
	}

	return map[string]interface{}{
		"service_name": name,
		"status":       "alive",
		"elapsed":      fmt.Sprintf("%.1d", time.Since(startTime).Milliseconds()),
		"message":      "Redis connection successful",
	}, nil
}

// getESClusterStats gets Elasticsearch cluster stats
func (s *Service) getESClusterStats(name string) (map[string]interface{}, error) {
	// Check if Elasticsearch is the doc engine
	docEngine := common.GetEnv(common.EnvDocEngine)
	if docEngine == "" {
		docEngine = "elasticsearch"
	}
	if docEngine != "elasticsearch" {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"message":      "error: Elasticsearch is not in use.",
		}, nil
	}

	// Get ES config from server config
	cfg := server.GetConfig()
	if cfg == nil || cfg.DocEngine().ES == nil {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"message":      "error: Elasticsearch configuration not found",
		}, nil
	}

	// Create ES engine and get cluster stats
	esEngine, err := elasticsearch.NewEngine(*cfg.DocEngine().ES)
	if err != nil {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"message":      fmt.Sprintf("error: %s", err.Error()),
		}, nil
	}
	defer esEngine.Close()

	clusterStats, err := esEngine.GetClusterStats()
	if err != nil {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"message":      fmt.Sprintf("error: %s", err.Error()),
		}, nil
	}

	return map[string]interface{}{
		"service_name": name,
		"status":       "alive",
		"message":      clusterStats,
	}, nil
}

// getInfinityStatus gets Infinity service status
func (s *Service) getInfinityStatus(name string) (map[string]interface{}, error) {
	// TODO: Implement actual Infinity health check
	return map[string]interface{}{
		"service_name": name,
		"status":       "unknown",
		"message":      "Infinity health check not implemented",
	}, nil
}

func (s *Service) checkOlapAlive(name string) (map[string]any, error) {
	unavailable := map[string]any{"service_name": name, "status": "timeout", "message": "ClickHouse unavailable"}
	cfg := server.GetConfig()
	if cfg == nil || !cfg.ClickHouse().Enabled {
		return map[string]any{"service_name": name, "status": "unknown", "message": "ClickHouse disabled"}, nil
	}
	if clickhouse.GetDriver() == nil {
		analytics := cfg.ClickHouse()
		if err := clickhouse.Init(&analytics, context.Background()); err != nil {
			return unavailable, nil
		}
	}
	status, err := clickhouse.GetDriver().Status()
	if err != nil {
		return unavailable, nil
	}
	return map[string]any{"service_name": name, "status": "alive", "message": status}, nil
}

// checkMultiRAGServerAlive checks if MultiRAG server is alive
func (s *Service) checkMultiRAGServerAlive(name string) (map[string]interface{}, error) {
	startTime := time.Now()

	// Get multirag config from allConfigs
	var host string
	var port int
	allConfigs, err := server.GetAllConfigs()
	if err != nil {
		return nil, err
	}
	for _, config := range allConfigs {
		if serviceType, ok := config["service_type"].(string); ok && serviceType == "multirag_server" {
			if h, ok := config["host"].(string); ok {
				host = h
			}
			if p, ok := config["port"].(int); ok {
				port = p
			}
			break
		}
	}

	// Default values
	if host == "" {
		host = "127.0.0.1"
	}
	if port == 0 {
		port = 9380
	}

	// Replace 0.0.0.0 with 127.0.0.1 for local check
	if host == "0.0.0.0" {
		host = "127.0.0.1"
	}

	url := fmt.Sprintf("http://%s:%d/v1/system/ping", host, port)

	// Create HTTP client with timeout
	client := &http.Client{
		Timeout: 10 * time.Second,
	}

	resp, err := client.Get(url)
	if err != nil {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"message":      fmt.Sprintf("error: %s", err.Error()),
		}, nil
	}
	defer resp.Body.Close()

	elapsed := time.Since(startTime).Milliseconds()
	if resp.StatusCode == 200 {
		return map[string]interface{}{
			"service_name": name,
			"status":       "alive",
			"message":      fmt.Sprintf("Confirm elapsed: %.1f ms.", float64(elapsed)),
		}, nil
	}

	return map[string]interface{}{
		"service_name": name,
		"status":       "timeout",
		"message":      fmt.Sprintf("Confirm elapsed: %.1f ms.", float64(elapsed)),
	}, nil
}

// checkMinioAlive checks if MinIO is alive
func (s *Service) checkMinioAlive(name string) (map[string]interface{}, error) {
	startTime := time.Now()

	// Get minio config from allConfigs
	var host string
	var port int
	var secure bool
	var verify bool = true

	allConfigs, err := server.GetAllConfigs()
	if err != nil {
		return nil, err
	}
	for _, config := range allConfigs {
		if serviceType, ok := config["service_type"].(string); ok && serviceType == "file_store" && config["name"] == "minio" {
			// Get host from config
			if h, ok := config["host"].(string); ok {
				host = h
			}

			if p, ok := config["port"].(int); ok {
				port = p
			} else if p, ok := config["port"].(float64); ok {
				port = int(p)
			} else if p, ok := config["port"].(string); ok {
				if parsedPort, err := strconv.Atoi(p); err == nil {
					port = parsedPort
				}
			}
			// Get secure from extra config
			if extra, ok := config["extra"].(map[string]interface{}); ok {
				if s, ok := extra["secure"].(bool); ok {
					secure = s
				} else if s, ok := extra["secure"].(string); ok {
					secure = s == "true" || s == "1" || s == "yes"
				}
				if v, ok := extra["verify"].(bool); ok {
					verify = v
				} else if v, ok := extra["verify"].(string); ok {
					verify = !(v == "false" || v == "0" || v == "no")
				}
			}
			break
		}
	}

	// Default host
	if host == "" {
		host = "localhost"
	}
	if port == 0 {
		port = 9000
	}

	// Determine scheme
	scheme := "http"
	if secure {
		scheme = "https"
	}

	url := fmt.Sprintf("%s://%s:%d/minio/health/live", scheme, host, port)

	// Create HTTP client with timeout
	client := &http.Client{
		Timeout: 10 * time.Second,
	}

	// If verify is false, we need to skip SSL verification
	if !verify && scheme == "https" {
		client.Transport = &http.Transport{
			TLSClientConfig: &tls.Config{InsecureSkipVerify: true},
		}
	}

	resp, err := client.Get(url)
	if err != nil {
		return map[string]interface{}{
			"service_name": name,
			"status":       "timeout",
			"message":      fmt.Sprintf("error: %s", err.Error()),
		}, nil
	}
	defer resp.Body.Close()

	elapsed := time.Since(startTime).Milliseconds()
	if resp.StatusCode == 200 {
		return map[string]interface{}{
			"service_name": name,
			"status":       "alive",
			"message":      fmt.Sprintf("Confirm elapsed: %.1f ms.", float64(elapsed)),
		}, nil
	}

	return map[string]interface{}{
		"service_name": name,
		"status":       "timeout",
		"message":      fmt.Sprintf("Confirm elapsed: %.1f ms.", float64(elapsed)),
	}, nil
}

// ShutdownService shutdown service
func (s *Service) ShutdownService(serviceID string) (map[string]interface{}, error) {
	return map[string]interface{}{
		"command":    "shutdown service",
		"service_id": serviceID,
		"error":      "shutdown service not implemented",
	}, nil
}

// RestartService restart service
func (s *Service) RestartService(serviceID string) (map[string]interface{}, error) {
	return map[string]interface{}{
		"command":    "restart service",
		"service_id": serviceID,
		"error":      "command 'restart service' isn't implemented",
	}, nil
}

// Variable/Settings methods

// AdminException admin exception error
type AdminException struct {
	Message string
	Code    int
}

// Error implement error interface
func (e *AdminException) Error() string {
	return e.Message
}

// NewAdminException create admin exception
func NewAdminException(message string) *AdminException {
	return &AdminException{
		Message: message,
		Code:    400,
	}
}

// GetVariable get variable by name
// Returns the exact system setting with the given name, or settings matching the
// given name prefix when an exact setting does not exist.
func (s *Service) GetVariable(ctx context.Context, varName string) ([]map[string]interface{}, error) {
	settings, err := s.systemSettingsDAO.GetByName(ctx, dao.DB, varName)
	if err != nil {
		return nil, err
	}

	if len(settings) == 0 {
		settings, err = s.systemSettingsDAO.GetByNamePrefix(ctx, dao.DB, varName)
		if err != nil {
			return nil, err
		}
		if len(settings) == 0 {
			return nil, NewAdminException("Can't get setting: " + varName)
		}
	}
	return common.FormatSystemSettings(settings), nil
}

// ListAllVariables get all variables
// Returns all system settings from database
func (s *Service) ListAllVariables(ctx context.Context) ([]map[string]interface{}, error) {
	settings, err := s.systemSettingsDAO.GetAll(ctx, dao.DB)
	if err != nil {
		return nil, err
	}

	return common.FormatSystemSettings(settings), nil
}

// SetVariable set variable
// Creates or updates a system setting
// If the setting exists, updates it; otherwise creates a new one
func (s *Service) SetVariable(ctx context.Context, varName, varValue string) error {
	if strings.TrimSpace(varName) == "" || len(varName) > 128 {
		return NewAdminException("Var name is required")
	}
	settings, err := s.systemSettingsDAO.GetByName(ctx, dao.DB, varName)
	if err != nil {
		return err
	}

	if len(settings) == 1 {
		setting := &settings[0]
		if err := common.ValidateSystemSettingValue(*setting, varValue); err != nil {
			return NewAdminException(err.Error())
		}
		setting.Value = varValue
		return s.systemSettingsDAO.UpdateByName(ctx, dao.DB, varName, setting)
	} else if len(settings) > 1 {
		return NewAdminException("Can't update more than 1 setting: " + varName)
	}

	dataType := common.InferSystemSettingDataType(varName)
	newSetting := &entity.SystemSettings{
		Name:     varName,
		Value:    varValue,
		Source:   "admin",
		DataType: dataType,
	}
	if err := common.ValidateSystemSettingValue(*newSetting, varValue); err != nil {
		return NewAdminException(err.Error())
	}
	return s.systemSettingsDAO.Create(ctx, dao.DB, newSetting)
}

// Config methods

// ListAllConfigs get all configs
// Returns all service configurations from the config file
func (s *Service) ListAllConfigs() ([]map[string]interface{}, error) {
	configs, err := server.GetAllConfigs()
	if err != nil {
		return nil, err
	}
	rows := make([]map[string]interface{}, 0, len(configs))
	for _, config := range configs {
		rows = append(rows, publicServiceConfig(config))
	}
	return rows, nil
}

// Environment methods

// ListEnvironments get all environments
// Returns important environment variables
func (s *Service) ListEnvironments() ([]map[string]interface{}, error) {
	result := make([]map[string]interface{}, 0)

	// DOC_ENGINE
	docEngine := common.GetEnv(common.EnvDocEngine)
	if docEngine == "" {
		docEngine = "elasticsearch"
	}
	result = append(result, map[string]interface{}{
		"env":   "DOC_ENGINE",
		"value": docEngine,
	})

	// DEFAULT_SUPERUSER_EMAIL
	defaultSuperuserEmail := common.GetEnv(common.EnvDefaultSuperuserEmail)
	if defaultSuperuserEmail == "" {
		defaultSuperuserEmail = "admin@multirag.com"
	}
	result = append(result, map[string]interface{}{
		"env":   common.EnvDefaultSuperuserEmail,
		"value": defaultSuperuserEmail,
	})

	// DB_TYPE
	dbType := common.GetEnv(common.EnvDBType)
	if dbType == "" {
		dbType = "mysql"
	}
	result = append(result, map[string]interface{}{
		"env":   "DB_TYPE",
		"value": dbType,
	})

	// DEVICE
	device := common.GetEnv(common.EnvDevice)
	if device == "" {
		device = "cpu"
	}
	result = append(result, map[string]interface{}{
		"env":   "DEVICE",
		"value": device,
	})

	// STORAGE_IMPL
	storageImpl := common.GetEnv(common.EnvStorageImpl)
	if storageImpl == "" {
		storageImpl = "MINIO"
	}
	result = append(result, map[string]interface{}{
		"env":   common.EnvStorageImpl,
		"value": storageImpl,
	})

	return result, nil
}

// Version methods

// GetVersion get MultiRAG version
func (s *Service) GetVersion() (string, string) {
	return common.GetMultiRAGVersion(), common.GetMultiRAGType()
}

// Sandbox methods

// ListSandboxProviders list sandbox providers
func (s *Service) ListSandboxProviders() ([]map[string]interface{}, error) {
	// TODO: Implement with sandbox manager
	return []map[string]interface{}{}, nil
}

// GetSandboxProviderSchema get sandbox provider schema
func (s *Service) GetSandboxProviderSchema(providerID string) (map[string]interface{}, error) {
	// TODO: Implement with sandbox manager
	return map[string]interface{}{}, nil
}

// GetSandboxConfig get sandbox config
func (s *Service) GetSandboxConfig() (map[string]interface{}, error) {
	// TODO: Implement with sandbox manager
	return map[string]interface{}{}, nil
}

// SetSandboxConfig set sandbox config
func (s *Service) SetSandboxConfig(providerType string, config map[string]interface{}, setActive bool) (map[string]interface{}, error) {
	// TODO: Implement with sandbox manager
	return map[string]interface{}{
		"provider_type": providerType,
		"config":        config,
		"set_active":    setActive,
	}, nil
}

// TestSandboxConnection test sandbox connection
func (s *Service) TestSandboxConnection(providerType string, config map[string]interface{}) (map[string]interface{}, error) {
	// TODO: Implement with sandbox manager
	return map[string]interface{}{
		"provider_type": providerType,
		"config":        config,
		"connected":     true,
	}, nil
}

const heartbeatTimeout = 30 * time.Second

func heartbeatServiceStatus(receivedAt, now time.Time) string {
	if age := now.Sub(receivedAt); !receivedAt.IsZero() && age >= 0 && age < heartbeatTimeout {
		return "alive"
	}
	return "timeout"
}

// HandleHeartbeat handle heartbeat
func (s *Service) HandleHeartbeat(message *common.BaseMessage) (common.ErrorCode, string) {
	status := &common.BaseMessage{
		ServerName: message.ServerName,
		ServerType: message.ServerType,
		Host:       message.Host,
		Port:       message.Port,
		Version:    message.Version,
		Timestamp:  message.Timestamp,
		Ext:        message.Ext,
	}

	return UpdateServer(message.ServerName, status)
}

// InitDefaultAdmin initialize default admin user
// This matches Python's init_default_admin behavior
func (s *Service) InitDefaultAdmin() error {
	cfg := server.GetConfig().DefaultSuperUser()

	// Query superusers
	var users []*entity.User
	err := dao.DB.Where("is_superuser = ? AND status = ?", true, "1").Find(&users).Error
	if err != nil {
		return fmt.Errorf("failed to query superusers: %w", err)
	}

	if len(users) == 0 {
		userID := utility.GenerateToken()
		accessToken := utility.GenerateToken()
		status := "1"
		loginChannel := "password"
		isSuperuser := true

		hashedPassword, err := common.HashPassword(cfg.Password)
		if err != nil {
			return fmt.Errorf("failed to hash password: %w", err)
		}

		user := &entity.User{
			ID:              userID,
			Email:           cfg.Email,
			Nickname:        cfg.Nickname,
			Password:        &hashedPassword,
			AccessToken:     &accessToken,
			Status:          &status,
			IsActive:        true,
			IsAuthenticated: true,
			IsAnonymous:     false,
			LoginChannel:    &loginChannel,
			IsSuperuser:     &isSuperuser,
		}

		if err := dao.DB.Transaction(func(tx *gorm.DB) error {
			if err := tx.Create(user).Error; err != nil {
				return fmt.Errorf("can't init admin: %w", err)
			}
			return s.addTenantForAdmin(tx, userID, cfg.Nickname)
		}); err != nil {
			return err
		}

		common.Info("Init default super user successfully")
		return nil
	}

	hasActiveAdmin := slices.ContainsFunc(users, func(user *entity.User) bool { return user.IsActive })
	if !hasActiveAdmin {
		return fmt.Errorf("no active admin. Please update 'is_active' in db manually")
	}

	for _, user := range users {
		if user.Email == cfg.Email {
			// Check if tenant exists
			var count int64
			if err := dao.DB.Model(&entity.Tenant{}).Where("id = ?", user.ID).Count(&count).Error; err != nil {
				return err
			}
			if count == 0 {
				nickname := cfg.Nickname
				if user.Nickname != "" {
					nickname = user.Nickname
				}
				if err := dao.DB.Transaction(func(tx *gorm.DB) error {
					return s.addTenantForAdmin(tx, user.ID, nickname)
				}); err != nil {
					return err
				}
			}
			break
		}
	}

	common.Info("Init default super user successfully")
	return nil
}

// addTenantForAdmin add tenant for admin user
func (s *Service) addTenantForAdmin(tx *gorm.DB, userID, nickname string) error {
	status := "1"
	role := "owner"
	tenantName := nickname + "'s Kingdom"

	tenant := &entity.Tenant{
		ID:   userID,
		Name: &tenantName,
	}

	if err := tx.Create(tenant).Error; err != nil {
		return err
	}

	userTenant := &entity.UserTenant{
		TenantID:  userID,
		UserID:    userID,
		InvitedBy: userID,
		Role:      role,
		Status:    &status,
	}

	return tx.Create(userTenant).Error
}

func (s *Service) ListIngestionTasks(ctx context.Context) ([]map[string]any, error) {
	return s.ingestionTaskService.ListAllForAdmin(ctx)
}

func (s *Service) RemoveIngestionTasks(ctx context.Context, tasks []string) ([]map[string]string, error) {
	return s.ingestionTaskService.RemoveMany(ctx, tasks, nil)
}

func (s *Service) StopIngestionTasks(ctx context.Context, tasks []string) ([]*entity.IngestionTask, error) {
	return s.ingestionTaskService.RequestStopMany(ctx, tasks, nil)
}

func (s *Service) StartService(serviceID string) (map[string]interface{}, error) {
	return map[string]interface{}{
		"command":    "start service",
		"service_id": serviceID,
		"error":      "command 'start service' isn't implemented",
	}, nil
}

func publicServiceConfig(config map[string]interface{}) map[string]interface{} {
	result := make(map[string]interface{})
	for _, key := range []string{"id", "name", "host", "port", "service_type", "status"} {
		if val, ok := config[key]; ok {
			result[key] = val
		}
	}
	if extra, ok := config["extra"].(map[string]interface{}); ok {
		visible := make(map[string]interface{})
		for _, key := range []string{"database", "db_name", "meta_type", "mq_type", "retrieval_type", "store_type"} {
			if val, ok := extra[key]; ok {
				visible[key] = val
			}
		}
		result["extra"] = visible
	}
	return result
}

func heartbeatServices(firstID int) []map[string]interface{} {
	result := make([]map[string]interface{}, 0)
	id := firstID
	serverList := GlobalServerStore.ListInfos()
	sort.Slice(serverList, func(i, j int) bool { return serverList[i].ServerName < serverList[j].ServerName })
	now := time.Now()
	for _, serverStatus := range serverList {
		serverItem := make(map[string]interface{})
		serverItem["name"] = serverStatus.ServerName
		serverItem["service_type"] = serverStatus.ServerType
		serverItem["id"] = id
		id++
		serverItem["host"] = serverStatus.Host
		serverItem["port"] = serverStatus.Port
		serverItem["status"] = heartbeatServiceStatus(serverStatus.Timestamp, now)
		result = append(result, serverItem)
	}
	return result
}

func (s *Service) ListAllModels(pageIndex, pageSize int) ([]map[string]any, int, error) {
	catalog := s.modelCatalog
	if catalog == nil {
		catalog = service.NewModelProviderService()
	}
	return catalog.ListAllModels(pageIndex, pageSize)
}

func (s *Service) GetModelByModelName(modelName string) (*models.Model, error) {
	catalog := s.modelCatalog
	if catalog == nil {
		catalog = service.NewModelProviderService()
	}
	return catalog.ShowModel(modelName)
}
