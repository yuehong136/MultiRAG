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
	"errors"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/server"
	"regexp"
	"strings"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

// UserService user service
type UserService struct {
	userDAO  *dao.UserDAO
	recovery *PasswordRecoveryService
}

// NewUserService create user service
func NewUserService() *UserService {
	return &UserService{
		userDAO: dao.NewUserDAO(),
	}
}

// RegisterRequest registration request
type RegisterRequest struct {
	Email    string `json:"email" binding:"required,email"`
	Password string `json:"password" binding:"required,min=6"`
	Nickname string `json:"nickname"`
}

// LoginRequest login request
type LoginRequest struct {
	Username string `json:"username" binding:"required"`
	Password string `json:"password" binding:"required"`
}

// EmailLoginRequest email login request
type EmailLoginRequest struct {
	Email    string `json:"email" binding:"required,email"`
	Password string `json:"password" binding:"required"`
}

// UpdateSettingsRequest update user settings request
type UpdateSettingsRequest struct {
	Password    *string `json:"password,omitempty"`
	NewPassword *string `json:"new_password,omitempty"`
	Nickname    *string `json:"nickname,omitempty"`
	Avatar      *string `json:"avatar,omitempty"`
	Language    *string `json:"language,omitempty"`
	ColorSchema *string `json:"color_schema,omitempty"`
	Timezone    *string `json:"timezone,omitempty"`
}

// ChangePasswordRequest change password request
type ChangePasswordRequest struct {
	Password    *string `json:"password,omitempty"`
	NewPassword *string `json:"new_password,omitempty"`
}

// UserResponse user response
type UserResponse struct {
	ID        string  `json:"id"`
	Email     string  `json:"email"`
	Nickname  string  `json:"nickname"`
	Status    *string `json:"status"`
	CreatedAt string  `json:"created_at"`
}

// Register user registration
func (s *UserService) Register(req *RegisterRequest) (*entity.User, common.ErrorCode, error) {
	cfg := server.GetConfig()
	if cfg == nil {
		return nil, common.CodeServerError, fmt.Errorf("Configuration unavailable.")
	}
	if req == nil || strings.TrimSpace(req.Nickname) == "" {
		return nil, common.CodeArgumentError, fmt.Errorf("nickname is required")
	}
	if cfg.RegisterEnabled == 0 {
		return nil, common.CodeOperatingError, fmt.Errorf("User registration is disabled!")
	}

	emailRegex := regexp.MustCompile(`^[\w\._-]+@([\w_-]+\.)+[\w-]{2,}$`)
	if !emailRegex.MatchString(req.Email) {
		return nil, common.CodeOperatingError, fmt.Errorf("Invalid email address: %s!", req.Email)
	}

	existUser, lookupErr := s.userDAO.GetByEmail(req.Email)
	if lookupErr != nil && !errors.Is(lookupErr, gorm.ErrRecordNotFound) {
		return nil, common.CodeServerError, fmt.Errorf("Unable to check existing user.")
	}
	if existUser != nil {
		return nil, common.CodeOperatingError, fmt.Errorf("Email: %s has already registered!", req.Email)
	}

	decryptedPassword, err := common.DecryptPassword(req.Password)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Fail to decrypt password")
	}

	// New regular accounts use the current Python backend password format.
	hashedPassword, err := common.HashPassword(decryptedPassword)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to hash password: %w", err)
	}

	userID := utility.GenerateToken()
	accessToken := utility.NewSessionToken()
	status := "1"
	loginChannel := "password"
	isSuperuser := false
	language, colorSchema, timezone := "English", "Bright", "UTC+8\tAsia/Shanghai"
	if strings.Contains(common.GetEnv(common.EnvLang), "zh_CN") {
		language = "Chinese"
	}
	now := time.Now().Truncate(time.Second)

	user := &entity.User{
		ID:              userID,
		AccessToken:     &accessToken,
		Email:           req.Email,
		Nickname:        req.Nickname,
		Password:        &hashedPassword,
		Status:          &status,
		IsActive:        true,
		IsAuthenticated: true,
		IsAnonymous:     false,
		Language:        &language, ColorSchema: &colorSchema, Timezone: &timezone, LastLoginTime: &now,
		LoginChannel: &loginChannel,
		IsSuperuser:  &isSuperuser,
	}

	tenantName := req.Nickname + "'s Kingdom"

	llmID := cfg.UserDefaultLLM.DefaultModels.ChatModel.Name
	if llmID == "" {
		llmID = ""
	}
	embdID := cfg.UserDefaultLLM.DefaultModels.EmbeddingModel.Name
	if embdID == "" {
		embdID = ""
	}
	asrID := cfg.UserDefaultLLM.DefaultModels.ASRModel.Name
	if asrID == "" {
		asrID = ""
	}
	img2txtID := cfg.UserDefaultLLM.DefaultModels.Image2TextModel.Name
	if img2txtID == "" {
		img2txtID = ""
	}
	rerankID := cfg.UserDefaultLLM.DefaultModels.RerankModel.Name
	if rerankID == "" {
		rerankID = ""
	}

	tenant := &entity.Tenant{
		ID:        userID,
		Name:      &tenantName,
		LLMID:     llmID,
		EmbdID:    embdID,
		ASRID:     asrID,
		Img2TxtID: img2txtID,
		RerankID:  rerankID,
		TTSID:     cfg.UserDefaultLLM.DefaultModels.TTSModel.Name,
		OCRID:     cfg.UserDefaultLLM.DefaultModels.OCRModel.Name,
		ParserIDs: "naive:General,qa:Q&A,resume:Resume,manual:Manual,table:Table,paper:Research Paper,book:Book,laws:Laws,presentation:Presentation,picture:Picture,one:One,audio:Audio,email:Email,tag:Tag",
		Status:    &status,
	}

	userTenantID := utility.GenerateToken()
	userTenant := &entity.UserTenant{
		ID:        userTenantID,
		UserID:    userID,
		TenantID:  userID,
		Role:      "owner",
		InvitedBy: userID,
		Status:    &status,
	}

	fileID := utility.GenerateToken()
	emptyLocation := ""
	rootFile := &entity.File{
		ID:        fileID,
		ParentID:  fileID,
		TenantID:  userID,
		CreatedBy: userID,
		Name:      "/",
		Location:  &emptyLocation,
		Type:      "folder",
		Size:      0,
	}

	if err := dao.DB.Transaction(func(tx *gorm.DB) error {
		for _, row := range []any{user, tenant, userTenant} {
			if err := tx.Create(row).Error; err != nil {
				return err
			}
		}
		if err := InitializeTenantModels(tx, tenant, cfg.UserDefaultLLM.DefaultModels); err != nil {
			return err
		}
		return tx.Create(rootFile).Error
	}); err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to initialize account.")
	}

	return user, common.CodeSuccess, nil
}

// Login user login
func (s *UserService) Login(req *LoginRequest) (*entity.User, common.ErrorCode, error) {
	if server.GetConfig().Authentication.DisablePasswordLogin {
		return nil, common.CodeForbidden, fmt.Errorf("password login is disabled")
	}
	// Get user by email (using username field as email)
	user, err := s.userDAO.GetByEmail(req.Username)
	if err != nil {
		return nil, common.CodeAuthenticationError, fmt.Errorf("invalid email or password")
	}

	if user.AccountKind == "external" {
		return nil, common.CodeForbidden, fmt.Errorf("password login unavailable")
	}
	// Decrypt password using RSA
	decryptedPassword, err := common.DecryptPassword(req.Password)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to decrypt password: %w", err)
	}

	// Verify password
	if user.Password == nil || !common.VerifyPassword(decryptedPassword, *user.Password) {
		return nil, common.CodeAuthenticationError, fmt.Errorf("invalid username or password")
	}

	if !activeUser(user) {
		return nil, common.CodeForbidden, fmt.Errorf("user is disabled")
	}

	return s.startSession(user)
}

// Only rotate credentials if the password we verified is still current.
// Saving the whole login snapshot could undo a concurrent password reset.
func (s *UserService) startSession(user *entity.User) (*entity.User, common.ErrorCode, error) {
	token := utility.NewSessionToken()
	now := time.Now().Truncate(time.Second)
	result := dao.DB.Model(&entity.User{}).
		Where("id = ? AND password = ? AND status = ? AND is_active AND is_authenticated AND NOT is_anonymous", user.ID, *user.Password, "1").
		Updates(map[string]any{"access_token": token, "last_login_time": now})
	if result.Error != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to start user session: %w", result.Error)
	}
	if result.RowsAffected != 1 {
		return nil, common.CodeAuthenticationError, fmt.Errorf("login credentials changed")
	}
	user.AccessToken = &token
	user.LastLoginTime = &now
	return user, common.CodeSuccess, nil
}

// LoginByEmail user login by email
// Returns user on success, or error with specific code:
// - CodeAuthenticationError (109): Email not registered or password mismatch
// - CodeServerError (500): Password decryption failure
// - CodeForbidden (403): Account disabled
func (s *UserService) LoginByEmail(req *EmailLoginRequest) (*entity.User, common.ErrorCode, error) {
	if server.GetConfig().Authentication.DisablePasswordLogin {
		return nil, common.CodeForbidden, fmt.Errorf("password login is disabled")
	}
	user, err := s.userDAO.GetByEmail(req.Email)
	if err != nil {
		return nil, common.CodeAuthenticationError, fmt.Errorf("email: %s is not registered!", req.Email)
	}

	if user.AccountKind == "external" {
		return nil, common.CodeForbidden, fmt.Errorf("password login unavailable")
	}
	decryptedPassword, err := common.DecryptPassword(req.Password)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("fail to crypt password")
	}

	if user.Password == nil || !common.VerifyPassword(decryptedPassword, *user.Password) {
		return nil, common.CodeAuthenticationError, fmt.Errorf("email and password do not match!")
	}

	if !activeUser(user) {
		return nil, common.CodeForbidden, fmt.Errorf("This account has been disabled, please contact the administrator!")
	}

	return s.startSession(user)
}

// GetUserByID get user by ID
func (s *UserService) GetUserByID(id uint) (*UserResponse, common.ErrorCode, error) {
	user, err := s.userDAO.GetByID(id)
	if err != nil {
		return nil, common.CodeNotFound, err
	}

	return &UserResponse{
		ID:       user.ID,
		Email:    user.Email,
		Nickname: user.Nickname,
		Status:   user.Status,
		CreatedAt: func() string {
			if user.CreateTime != nil {
				return entity.TimeFromTimestamp(*user.CreateTime).Format("2006-01-02 15:04:05")
			}
			return ""
		}(),
	}, common.CodeSuccess, nil
}

// ListUsers list users
func (s *UserService) ListUsers(page, pageSize int) ([]*UserResponse, int64, common.ErrorCode, error) {
	offset := (page - 1) * pageSize
	users, total, err := s.userDAO.List(offset, pageSize)
	if err != nil {
		return nil, 0, common.CodeServerError, err
	}

	responses := make([]*UserResponse, len(users))
	for i, user := range users {
		responses[i] = &UserResponse{
			ID:       user.ID,
			Email:    user.Email,
			Nickname: user.Nickname,
			Status:   user.Status,
			CreatedAt: func() string {
				if user.CreateTime != nil {
					return entity.TimeFromTimestamp(*user.CreateTime).Format("2006-01-02 15:04:05")
				}
				return ""
			}(),
		}
	}

	return responses, total, common.CodeSuccess, nil
}

// GetUserByToken gets user by authorization header
// Current main API JWTs resolve their signed user id subject against current SQL state.
// Previously issued Go CLI tokens remain valid against their stored access token.
func (s *UserService) GetUserByToken(authorization string) (*entity.User, common.ErrorCode, error) {
	secret := server.GetSecretKey()
	if secret == "" {
		return nil, common.CodeUnauthorized, fmt.Errorf("signing key unavailable")
	}
	var user *entity.User
	var err error
	if claims, jwtErr := utility.ParseUserJWT(authorization, secret); jwtErr == nil {
		user, err = s.userDAO.GetByUserID(claims.Subject)
		if err == nil && (user == nil || !utility.MatchesUserSession(claims.ID, user.AccessToken)) {
			return nil, common.CodeUnauthorized, fmt.Errorf("invalid user session")
		}
	} else {
		// Existing CLI sessions may still hold a previously issued signed token.
		accessToken, decodeErr := utility.ExtractAccessToken(authorization, secret)
		if decodeErr != nil || len(accessToken) < 32 {
			return nil, common.CodeUnauthorized, fmt.Errorf("invalid authorization token")
		}
		user, err = s.userDAO.GetByAccessToken(accessToken)
	}
	if err != nil || !validAuthenticatedUser(user) {
		return nil, common.CodeUnauthorized, fmt.Errorf("invalid authorization user")
	}

	return user, common.CodeSuccess, nil
}

// UpdateUserAccessToken updates user's access token
func (s *UserService) UpdateUserAccessToken(user *entity.User, token string) error {
	return s.userDAO.UpdateAccessToken(user, token)
}

// Logout invalidates user's access token
func (s *UserService) Logout(user *entity.User) (common.ErrorCode, error) {
	// Invalidate token by setting it to an invalid value
	// Similar to Python implementation: "INVALID_" + secrets.token_hex(16)
	invalidToken := "INVALID_" + utility.GenerateToken()
	err := s.UpdateUserAccessToken(user, invalidToken)
	if err != nil {
		return common.CodeServerError, err
	}
	return common.CodeSuccess, nil
}

// GetUserProfile returns user profile information
func (s *UserService) GetUserProfile(user *entity.User) map[string]interface{} {
	// Format create time and date (from database fields)
	createTime := user.CreateTime
	createDate := ""
	if user.CreateDate != nil {
		createDate = user.CreateDate.Format("2006-01-02T15:04:05")
	}

	// Format update time and date (from database fields)
	var updateTime int64
	updateDate := ""
	if user.UpdateTime != nil {
		updateTime = *user.UpdateTime
	}
	if user.UpdateDate != nil {
		updateDate = user.UpdateDate.Format("2006-01-02T15:04:05")
	}

	// Format last login time
	var lastLoginTime string
	if user.LastLoginTime != nil {
		lastLoginTime = user.LastLoginTime.Format("2006-01-02T15:04:05")
	}

	// Get avatar
	var avatar interface{}
	if user.Avatar != nil {
		avatar = *user.Avatar
	} else {
		avatar = nil
	}

	// Get color schema
	colorSchema := "Bright"
	if user.ColorSchema != nil && *user.ColorSchema != "" {
		colorSchema = *user.ColorSchema
	}

	// Get language
	language := "English"
	if user.Language != nil && *user.Language != "" {
		language = *user.Language
	}

	// Get timezone
	timezone := "UTC+8\tAsia/Shanghai"
	if user.Timezone != nil && *user.Timezone != "" {
		timezone = *user.Timezone
	}

	// Get login channel
	loginChannel := "password"
	if user.LoginChannel != nil && *user.LoginChannel != "" {
		loginChannel = *user.LoginChannel
	}

	// Get status
	status := "1"
	if user.Status != nil {
		status = *user.Status
	}

	// Get is_superuser
	isSuperuser := false
	if user.IsSuperuser != nil {
		isSuperuser = *user.IsSuperuser
	}

	return map[string]interface{}{
		"avatar":           avatar,
		"color_schema":     colorSchema,
		"create_date":      createDate,
		"create_time":      createTime,
		"email":            user.Email,
		"id":               user.ID,
		"is_active":        user.IsActive,
		"is_anonymous":     user.IsAnonymous,
		"is_authenticated": user.IsAuthenticated,
		"is_superuser":     isSuperuser,
		"language":         language,
		"last_login_time":  lastLoginTime,
		"login_channel":    loginChannel,
		"nickname":         user.Nickname,
		"status":           status,
		"timezone":         timezone,
		"update_date":      updateDate,
		"update_time":      updateTime,
	}
}

// UpdateUserSettings updates user settings
func (s *UserService) UpdateUserSettings(user *entity.User, req *UpdateSettingsRequest) (common.ErrorCode, error) {

	if user == nil || user.ID == "" || req == nil {
		return common.CodeAuthenticationError, fmt.Errorf("No authorization.")
	}
	updates := map[string]interface{}{}
	if req.NewPassword != nil && req.Password == nil {
		return common.CodeArgumentError, fmt.Errorf("current password is required")
	}
	if req.Password != nil {
		old, err := common.DecryptPassword(*req.Password)
		if err != nil || user.Password == nil || !common.VerifyPassword(old, *user.Password) {
			return common.CodeAuthenticationError, fmt.Errorf("Password error!")
		}
		if req.NewPassword != nil {
			next, err := common.DecryptPassword(*req.NewPassword)
			if err != nil || len(next) < 6 || len(next) > 72 {
				return common.CodeArgumentError, fmt.Errorf("Invalid new password.")
			}
			hash, err := common.HashPassword(next)
			if err != nil {
				return common.CodeServerError, fmt.Errorf("Unable to update password.")
			}
			updates["password"] = hash
			updates["access_token"] = "INVALID_" + utility.GenerateToken()
		}
	}
	for key, value := range map[string]*string{"nickname": req.Nickname, "avatar": req.Avatar, "language": req.Language, "color_schema": req.ColorSchema, "timezone": req.Timezone} {
		if value != nil {
			updates[key] = *value
		}
	}
	if len(updates) > 0 {
		query := dao.DB.Model(&entity.User{}).Where("id = ?", user.ID)
		if req.NewPassword != nil {
			query = query.Where("password = ?", *user.Password)
		}
		result := query.Updates(updates)
		if result.Error != nil || result.RowsAffected != 1 {
			return common.CodeServerError, fmt.Errorf("Unable to update settings.")
		}
	}
	return common.CodeSuccess, nil
}

// ChangePassword changes user password
func (s *UserService) ChangePassword(user *entity.User, req *ChangePasswordRequest) (common.ErrorCode, error) {
	if user == nil || req == nil || req.Password == nil || user.Password == nil || !common.VerifyPassword(*req.Password, *user.Password) {
		return common.CodeBadRequest, fmt.Errorf("current password is incorrect")
	}
	if req.NewPassword == nil || len(*req.NewPassword) < 6 || len(*req.NewPassword) > 72 {
		return common.CodeArgumentError, fmt.Errorf("invalid new password")
	}
	hash, err := common.HashPassword(*req.NewPassword)
	if err != nil {
		return common.CodeServerError, fmt.Errorf("failed to hash new password: %w", err)
	}
	result := dao.DB.Model(&entity.User{}).Where("id = ? AND password = ?", user.ID, *user.Password).
		Updates(map[string]any{"password": hash, "access_token": "INVALID_" + utility.GenerateToken()})
	if result.Error != nil || result.RowsAffected != 1 {
		return common.CodeServerError, fmt.Errorf("unable to update password")
	}
	return common.CodeSuccess, nil
}

// LoginChannel represents a login channel response
type LoginChannel struct {
	Channel     string `json:"channel"`
	DisplayName string `json:"display_name"`
	Icon        string `json:"icon"`
}

// GetLoginChannels gets all supported authentication channels
func (s *UserService) GetLoginChannels() ([]*LoginChannel, common.ErrorCode, error) {
	cfg := server.GetConfig()
	channels := make([]*LoginChannel, 0)

	for channel, oauthCfg := range cfg.OAuth {
		displayName := oauthCfg.DisplayName
		if displayName == "" {
			displayName = strings.Title(channel)
		}

		icon := oauthCfg.Icon
		if icon == "" {
			icon = "sso"
		}

		channels = append(channels, &LoginChannel{
			Channel:     channel,
			DisplayName: displayName,
			Icon:        icon,
		})
	}

	return channels, common.CodeSuccess, nil
}

// SetTenantInfoRequest represents the request for setting tenant info
type SetTenantInfoRequest struct {
	TenantID  *string `json:"tenant_id,omitempty"`
	ASRID     *string `json:"asr_id,omitempty"`
	EmbdID    *string `json:"embd_id,omitempty"`
	Img2TxtID *string `json:"img2txt_id,omitempty"`
	LLMID     *string `json:"llm_id,omitempty"`
	RerankID  *string `json:"rerank_id,omitempty"`
	TTSID     *string `json:"tts_id,omitempty"`
	OCRID     *string `json:"ocr_id,omitempty"`
}

// SetTenantInfo updates only the caller's managed tenant and resolves model ownership atomically.
func (s *UserService) SetTenantInfo(userID string, req *SetTenantInfoRequest) error {
	if userID == "" || req == nil {
		return fmt.Errorf("No authorization.")
	}
	tenantID := userID
	if req.TenantID != nil {
		tenantID = *req.TenantID
	}
	if tenantID != userID {
		return fmt.Errorf("No authorization.")
	}
	return dao.DB.Transaction(func(tx *gorm.DB) error {
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ?", tenantID).Take(&tenant).Error; err != nil {
			return fmt.Errorf("Unable to read tenant.")
		}
		updates := map[string]interface{}{}
		fields := []struct {
			key, kind string
			value     *string
		}{{"llm_id", "chat", req.LLMID}, {"embd_id", "embedding", req.EmbdID}, {"asr_id", "speech2text", req.ASRID}, {"img2txt_id", "image2text", req.Img2TxtID}, {"rerank_id", "rerank", req.RerankID}, {"tts_id", "tts", req.TTSID}, {"ocr_id", "ocr", req.OCRID}}
		for _, f := range fields {
			if f.value == nil {
				continue
			}
			value := *f.value
			if value == "" {
				updates[f.key] = ""
				updates["tenant_"+f.key] = nil
				continue
			}
			if id, ok := registeredSelector(value); ok {
				model, instance, provider, err := getModelInstanceAndProviderByID(tx.Clauses(clause.Locking{Strength: "SHARE"}), tenantID, id, entity.ModelTypeFromString(f.kind))
				if err != nil {
					return fmt.Errorf("model is unavailable for this tenant and capability")
				}
				updates[f.key] = model.ModelName + "@" + instance.InstanceName + "@" + provider.ProviderName
				updates["tenant_"+f.key] = id
				continue
			}
			name, factory := NewTenantLLMService().SplitModelNameAndFactory(value)
			var rows []entity.TenantLLM
			q := tx.Where("tenant_id = ? AND llm_name = ? AND mdl_type = ? AND status = ?", tenantID, name, f.kind, "1")
			if factory != "" {
				q = q.Where("llm_factory = ?", factory)
			}
			if err := q.Limit(2).Find(&rows).Error; err != nil {
				return fmt.Errorf("Unable to resolve model.")
			}
			if len(rows) != 1 {
				return fmt.Errorf("Model is unavailable for this tenant and capability.")
			}
			updates[f.key] = value
			updates["tenant_"+f.key] = fmt.Sprint(rows[0].ID)
		}
		if len(updates) == 0 {
			return nil
		}
		if err := tx.Model(&entity.Tenant{}).Where("id = ?", tenantID).Updates(updates).Error; err != nil {
			return fmt.Errorf("Unable to update tenant models.")
		}
		return nil
	})
}

// UserTenantService user tenant service
// Provides business logic for user-tenant relationship management
type UserTenantService struct {
	userTenantDAO *dao.UserTenantDAO
}

// NewUserTenantService creates a new UserTenantService instance
func NewUserTenantService() *UserTenantService {
	return &UserTenantService{
		userTenantDAO: dao.NewUserTenantDAO(),
	}
}

// UserTenantRelation represents a user-tenant relationship response
// This structure matches the Python implementation's return format
type UserTenantRelation struct {
	ID       string `json:"id"`
	UserID   string `json:"user_id"`
	TenantID string `json:"tenant_id"`
	Role     string `json:"role"`
}

// GetUserTenantRelationByUserID retrieves all user-tenant relationships for a given user ID
//
// This method returns a list of user-tenant relationships with selected fields:
//   - id: the relationship ID
//   - user_id: the user ID
//   - tenant_id: the tenant ID
//   - role: the user's role in the tenant
//
// Parameters:
//   - userID: the unique identifier of the user
//
// Returns:
//   - []*UserTenantRelation: list of user-tenant relationships
//   - error: error if the operation fails, nil otherwise
func (s *UserTenantService) GetUserTenantRelationByUserID(userID string) ([]*UserTenantRelation, error) {
	relations, err := s.userTenantDAO.GetByUserID(userID)
	if err != nil {
		return nil, err
	}

	result := make([]*UserTenantRelation, len(relations))
	for i, rel := range relations {
		result[i] = convertToUserTenantRelation(rel)
	}

	return result, nil
}

// convertToUserTenantRelation converts entity.UserTenant to UserTenantRelation
func convertToUserTenantRelation(userTenant *entity.UserTenant) *UserTenantRelation {
	return &UserTenantRelation{
		ID:       userTenant.ID,
		UserID:   userTenant.UserID,
		TenantID: userTenant.TenantID,
		Role:     userTenant.Role,
	}
}

// GetUserByAPIToken gets user by access key from Authorization header.
// This is used for API token authentication.
// The authorization parameter should be in format: "Bearer <token>" or just "<token>".
func (s *UserService) GetUserByAPIToken(authorization string) (*entity.User, common.ErrorCode, error) {
	if authorization == "" {
		return nil, common.CodeUnauthorized, fmt.Errorf("authorization header is empty")
	}

	// Expected format: "Bearer <token>" or "<token>"
	parts := strings.Split(authorization, " ")
	var token string
	switch len(parts) {
	case 2:
		token = parts[1]
	case 1:
		token = parts[0]
	default:
		return nil, common.CodeUnauthorized, fmt.Errorf("invalid authorization format")
	}

	// Query API token from database
	apiTokenDAO := dao.NewAPITokenDAO()
	userToken, err := apiTokenDAO.GetUserByAPIToken(token)
	if err != nil {
		return nil, common.CodeUnauthorized, fmt.Errorf("invalid access token")
	}

	// Get user by tenant_id from API token (tenant_id equals the owner user's id)
	user, err := s.userDAO.GetByTenantID(userToken.TenantID)
	if err != nil {
		return nil, common.CodeUnauthorized, fmt.Errorf("user not found for this access token")
	}

	// API keys remain independent of web logout, but never bypass account state.
	if !activeUser(user) || user.AccessToken == nil || *user.AccessToken == "" {
		return nil, common.CodeUnauthorized, fmt.Errorf("user has empty access_token in database")
	}

	return user, common.CodeSuccess, nil
}

// GetUserByBetaAPIToken validates one Bearer credential and its object binding
// before resolving a live tenant owner. An API token is never a beta fallback.
func (s *UserService) GetUserByBetaAPIToken(authorization, searchID string) (*entity.User, common.ErrorCode, error) {
	invalid := errors.New("invalid beta access token")
	parts := strings.Fields(authorization)
	if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") || strings.Contains(parts[1], ",") {
		return nil, common.CodeUnauthorized, invalid
	}
	key := parts[1]
	tokens, err := dao.NewAPITokenDAO().GetByBeta(key)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeUnauthorized, invalid
		}
		return nil, common.CodeServerError, err
	}
	token := tokens[0]
	source, boundID := "", ""
	if token.Source != nil {
		source = *token.Source
	}
	if token.DialogID != nil {
		boundID = *token.DialogID
	}
	if token.TenantID == "" || (boundID != "" && boundID != searchID) {
		return nil, common.CodeUnauthorized, invalid
	}
	if strings.HasPrefix(key, "sbd_") {
		if source != "search_detail" || boundID == "" || token.Beta != nil {
			return nil, common.CodeUnauthorized, invalid
		}
		memberships, err := dao.NewUserTenantDAO().GetActiveByUserID(token.TenantID)
		if err != nil {
			return nil, common.CodeServerError, err
		}
		owner := false
		for _, membership := range memberships {
			if membership.TenantID == token.TenantID && membership.Role == "owner" {
				owner = true
				break
			}
		}
		if !owner {
			return nil, common.CodeUnauthorized, invalid
		}
	} else if token.Beta == nil || *token.Beta != key || (source != "" && source != "none" && source != "search") || (source == "search" && boundID == "") {
		return nil, common.CodeUnauthorized, invalid
	}
	if _, err = dao.NewTenantDAO().GetByID(token.TenantID); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeUnauthorized, invalid
		}
		return nil, common.CodeServerError, err
	}
	user, err := s.userDAO.GetByTenantID(token.TenantID)
	if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeServerError, err
	}
	if !activeUser(user) || user.AccessToken == nil || *user.AccessToken == "" {
		return nil, common.CodeUnauthorized, invalid
	}
	return user, common.CodeSuccess, nil
}

func validAuthenticatedUser(user *entity.User) bool {
	return user.CanSignIn() && !user.SignedOut()
}

func (s *UserService) LoginAdmin(req *EmailLoginRequest) (*entity.User, common.ErrorCode, error) {
	user, err := s.userDAO.GetByEmail(req.Email)
	if err != nil || user.IsSuperuser == nil || !*user.IsSuperuser {
		return nil, common.CodeForbidden, fmt.Errorf("only superuser can login admin system")
	}
	return s.LoginByEmail(req)
}

func activeUser(user *entity.User) bool {
	return user.CanSignIn()
}
