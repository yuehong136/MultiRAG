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
	"context"
	"errors"
	"strings"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
)

type relatedQuestionsService interface {
	GenerateRelatedQuestions(context.Context, string, string, string) ([]string, error)
}

// ChatRecommendationRequest contains the caller's question and optional saved search.
type ChatRecommendationRequest struct {
	Question string `json:"question"`
	SearchID string `json:"search_id,omitempty"`
}

// Recommendation handles POST /api/v1/chat/recommendation.
func (h *ChatHandler) Recommendation(c *gin.Context) {
	runRecommendation(c, h.llm)
}

func runRecommendation(c *gin.Context, svc relatedQuestionsService) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, message)
		return
	}
	if user == nil || strings.TrimSpace(user.ID) == "" {
		jsonError(c, common.CodeUnauthorized, "User not found")
		return
	}
	var req ChatRecommendationRequest
	if err := bindObjectJSON(c, &req); err != nil || strings.TrimSpace(req.Question) == "" || req.SearchID != strings.TrimSpace(req.SearchID) {
		jsonError(c, common.CodeArgumentError, "Invalid related questions request")
		return
	}
	if svc == nil {
		jsonError(c, common.CodeOperatingError, "Related questions are unavailable")
		return
	}
	questions, err := svc.GenerateRelatedQuestions(c.Request.Context(), user.ID, req.Question, req.SearchID)
	if err != nil {
		switch {
		case errors.Is(err, service.ErrSearchbotArgument):
			jsonError(c, common.CodeArgumentError, "Invalid related questions request")
		case errors.Is(err, service.ErrSearchbotAccessDenied):
			jsonError(c, common.CodeAuthenticationError, "No authorization for the selected search")
		default:
			jsonError(c, common.CodeOperatingError, "Related questions are unavailable")
		}
		return
	}
	if questions == nil {
		questions = []string{}
	}
	jsonResponse(c, common.CodeSuccess, questions, "")
}
