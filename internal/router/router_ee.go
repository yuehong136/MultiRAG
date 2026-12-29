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

package router

import (
	"github.com/gin-gonic/gin"

	"multirag/internal/common"
)

// RegisterEENoAuthRouter registers login channels and callbacks before a session exists.
func RegisterEENoAuthRouter(apiNoAuth *gin.RouterGroup, r *Router) {
	apiNoAuth.GET("/auth/login/channels", r.userHandler.GetLoginChannels)
	apiNoAuth.GET("/auth/login/:channel", r.userHandler.OAuthLogin)
	// GitHub, Lark and configured providers share state and error handling.
	apiNoAuth.GET("/auth/oauth/:channel/callback", r.userHandler.OAuthCallback)
	apiNoAuth.GET("/auth/oauth/callback", unavailableAuthFeature)
	apiNoAuth.GET("/auth/icbc/callback", unavailableAuthFeature)
	apiNoAuth.GET("/auth/azure/callback", unavailableAuthFeature)
	apiNoAuth.GET("/auth/azure/login", unavailableAuthFeature)
	apiNoAuth.POST("/auth/register/captcha", unavailableAuthFeature)
	apiNoAuth.POST("/auth/register/otp", unavailableAuthFeature)
	apiNoAuth.POST("/auth/register/otp/verify", unavailableAuthFeature)
}

// These edition-specific endpoints must not issue credentials or disclose account data.
func unavailableAuthFeature(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, 501, common.CodeNotImplemented, nil, "Feature unavailable")
}
