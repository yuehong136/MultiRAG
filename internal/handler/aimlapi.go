package handler

import (
	"encoding/json"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/service"
)

func (h *ProviderHandler) StartAIMLAPIAuthorization(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	fields, err := objectRequest(c)
	if err != nil || len(fields) != 0 || c.Request.URL.RawQuery != "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Expected an empty authorization request.")
		return
	}
	result, code := service.StartAIMLAPIAuthorization(c.Request.Context(), user.ID)
	respondAIMLAPI(c, result, code)
}

func (h *ProviderHandler) PollAIMLAPIAuthorization(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	fields, err := objectRequest(c)
	var requestID string
	if err != nil || len(fields) != 1 || c.Request.URL.RawQuery != "" || json.Unmarshal(fields["request_id"], &requestID) != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Expected an authorization request ID.")
		return
	}
	result, code := service.PollAIMLAPIAuthorization(c.Request.Context(), user.ID, requestID)
	respondAIMLAPI(c, result, code)
}

func respondAIMLAPI(c *gin.Context, result map[string]any, code common.ErrorCode) {
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, "Unable to complete AIMLAPI authorization.")
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}
