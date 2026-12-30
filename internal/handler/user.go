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

package handler

import (
	"fmt"
	"multirag/internal/common"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/utility"
	"net/http"
	"strconv"

	"github.com/gin-gonic/gin"

	"multirag/internal/service"
)

// UserHandler user handler
type UserHandler struct {
	userService *service.UserService
}

// NewUserHandler create user handler
func NewUserHandler(userService *service.UserService) *UserHandler {
	return &UserHandler{
		userService: userService,
	}
}

// Register user registration
// @Summary User Registration
// @Description Create new user
// @Tags users
// @Accept json
// @Produce json
// @Param request body service.RegisterRequest true "registration info"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/users [post]
func (h *UserHandler) Register(c *gin.Context) {
	var req service.RegisterRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, false, err.Error())
		return
	}

	user, code, err := h.userService.Register(c.Request.Context(), &req)
	if err != nil {
		common.ResponseWithCodeData(c, code, false, err.Error())
		return
	}

	secretKey := server.GetSecretKey()
	authToken, err := utility.SignUserJWT(user.ID, secretKey, user.AccessToken)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, false, "Failed to generate auth token")
		return
	}

	c.Header("Authorization", authToken)
	c.Header("Access-Control-Allow-Origin", "*")
	c.Header("Access-Control-Allow-Methods", "*")
	c.Header("Access-Control-Allow-Headers", "*")
	c.Header("Access-Control-Expose-Headers", "Authorization")

	profile := h.userService.GetUserProfile(c.Request.Context(), user)
	common.SuccessWithData(c, profile, fmt.Sprintf("%s, welcome aboard!", req.Nickname))
}

// Login user login
// @Summary User Login
// @Description User login verification
// @Tags users
// @Accept json
// @Produce json
// @Param request body service.LoginRequest true "login info"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/users/login [post]
func (h *UserHandler) Login(c *gin.Context) {
	audit := startAuthOperation("login")
	defer audit.finish(c)

	var req service.LoginRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		audit.respondFailure(c, common.CodeBadRequest, err)
		return
	}

	user, code, err := h.userService.Login(c.Request.Context(), &req)
	if err != nil {
		audit.respondFailure(c, code, err)
		return
	}

	audit.userID = user.ID
	// Sign the current main API JWT using the shared startup key.
	secretKey := server.GetSecretKey()
	authToken, err := utility.SignUserJWT(user.ID, secretKey, user.AccessToken)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, false, "Failed to generate auth token")
		return
	}

	// Set Authorization header with signed token
	c.Header("Authorization", authToken)
	// Set CORS headers
	c.Header("Access-Control-Allow-Origin", "*")
	c.Header("Access-Control-Allow-Methods", "*")
	c.Header("Access-Control-Allow-Headers", "*")
	c.Header("Access-Control-Expose-Headers", "Authorization")

	profile := h.userService.GetUserProfile(c.Request.Context(), user)
	audit.code = common.CodeSuccess
	common.SuccessWithData(c, profile, "Welcome back!")
}

// LoginByEmail user login by email
// @Summary User Login by Email
// @Description User login verification using email
// @Tags users
// @Accept json
// @Produce json
// @Param request body service.EmailLoginRequest true "login info with email"
// @Success 200 {object} map[string]interface{}
// @Router /v1/user/login [post]
func (h *UserHandler) LoginByEmail(c *gin.Context) {
	audit := startAuthOperation("login")
	defer audit.finish(c)

	var req service.EmailLoginRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		audit.respondFailure(c, common.CodeBadRequest, err)
		return
	}

	if !local.IsAdminAvailable() {
		license := local.GetAdminStatus()
		audit.code = common.CodeAuthenticationError
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, "No", license.Reason)
		return
	}

	user, code, err := h.userService.LoginByEmail(c.Request.Context(), &req)
	if err != nil {
		audit.respondFailure(c, code, err)
		return
	}

	audit.userID = user.ID
	secretKey := server.GetSecretKey()
	authToken, err := utility.SignUserJWT(user.ID, secretKey, user.AccessToken)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, false, "Failed to generate auth token")
		return
	}

	c.Header("Authorization", authToken)
	c.Header("Access-Control-Allow-Origin", "*")
	c.Header("Access-Control-Allow-Methods", "*")
	c.Header("Access-Control-Allow-Headers", "*")
	c.Header("Access-Control-Expose-Headers", "Authorization")

	profile := h.userService.GetUserProfile(c.Request.Context(), user)
	audit.code = common.CodeSuccess
	common.SuccessWithData(c, profile, "Welcome back!")
}

// GetUserByID get user by ID
// @Summary Get User Info
// @Description Get user details by ID
// @Tags users
// @Accept json
// @Produce json
// @Param id path int true "user ID"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/users/{id} [get]
func (h *UserHandler) GetUserByID(c *gin.Context) {
	idStr := c.Param("id")
	id, err := strconv.ParseUint(idStr, 10, 32)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, false, "invalid user id")
		return
	}

	user, code, err := h.userService.GetUserByID(c.Request.Context(), uint(id))
	if err != nil {
		common.ResponseWithCodeData(c, code, false, err.Error())
		return
	}

	common.SuccessWithData(c, user, "success")
}

// Logout user logout
// @Summary User Logout
// @Description Logout user and invalidate access token
// @Tags users
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Success 200 {object} map[string]interface{}
// @Router /v1/user/logout [post]
func (h *UserHandler) Logout(c *gin.Context) {
	audit := startAuthOperation("logout")
	defer audit.finish(c)

	// Same as AuthMiddleware@auth.go
	token := c.GetHeader("Authorization")
	if token == "" {
		audit.code = common.CodeUnauthorized
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, common.CodeUnauthorized, nil, "Missing Authorization header")
		c.Abort()
		return
	}

	// Get user by access token
	user, code, err := h.userService.GetUserByToken(c.Request.Context(), token)
	if err != nil {
		audit.code = code
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, "Invalid access token")
		c.Abort()
		return
	}

	audit.userID = user.ID
	// Logout user
	code, err = h.userService.Logout(c.Request.Context(), user)
	if err != nil {
		audit.respondFailure(c, code, err)
		return
	}

	audit.code = common.CodeSuccess
	common.SuccessWithData(c, true, "success")
}

// Info get user profile information
// @Summary Get User Profile
// @Description Get current user's profile information
// @Tags users
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Success 200 {object} map[string]interface{}
// @Router /v1/user/info [get]
func (h *UserHandler) Info(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	// Get user profile
	profile := h.userService.GetUserProfile(c.Request.Context(), user)

	common.SuccessWithData(c, profile, "success")
}

// Setting update user settings
// @Summary Update User Settings
// @Description Update current user's settings
// @Tags users
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body service.UpdateSettingsRequest true "user settings"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/users/me [patch]
func (h *UserHandler) Setting(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}

	// Parse request
	var req service.UpdateSettingsRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, false, "Invalid settings payload.")
		return
	}

	// Update user settings
	code, err := h.userService.UpdateUserSettings(c.Request.Context(), user, &req)
	if err != nil {
		common.ResponseWithCodeData(c, code, false, err.Error())
		return
	}

	common.SuccessWithData(c, true, "success")
}

// ChangePassword change user password
// @Summary Change User Password
// @Description Change current user's password
// @Tags users
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body service.ChangePasswordRequest true "password change info"
// @Success 200 {object} map[string]interface{}
// @Router /v1/user/setting/password [post]
func (h *UserHandler) ChangePassword(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	// Parse request
	var req service.ChangePasswordRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, false, err.Error())
		return
	}

	// Change password
	code, err := h.userService.ChangePassword(c.Request.Context(), user, &req)
	if err != nil {
		common.ResponseWithCodeData(c, code, false, err.Error())
		return
	}

	common.SuccessWithData(c, true, "password changed successfully")
}

// GetLoginChannels get all supported authentication channels
// @Summary Get Login Channels
// @Description Get all supported OAuth authentication channels
// @Tags users
// @Accept json
// @Produce json
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/auth/login/channels [get]
func (h *UserHandler) GetLoginChannels(c *gin.Context) {
	channels, code, err := h.userService.GetLoginChannels()
	if err != nil {
		common.ResponseWithCodeData(c, code, []interface{}{}, "Load channels failure, error: "+err.Error())
		return
	}

	common.SuccessWithData(c, channels, "success")
}

// SetTenantInfo update tenant information
// @Summary Set Tenant Info
// @Description Update tenant model configuration
// @Tags users
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body service.SetTenantInfoRequest true "tenant info"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/users/me/models [patch]
func (h *UserHandler) SetTenantInfo(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req service.SetTenantInfoRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, false, "Invalid model settings payload.")
		return
	}

	err := h.userService.SetTenantInfo(c.Request.Context(), user.ID, &req)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, false, err.Error())
		return
	}

	common.SuccessWithData(c, true, "success")
}
