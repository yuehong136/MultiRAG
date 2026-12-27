package handler

import (
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity/models"
	"net/http"
)

type EmbedTextRequest struct {
	ModelID      modelSelectionID `json:"model_id"`
	ProviderName string           `json:"provider_name"`
	InstanceName string           `json:"instance_name"`
	ModelName    string           `json:"model_name"`
	Texts        []string         `json:"texts" binding:"required,min=1"`
	Dimension    int              `json:"dimension" binding:"gte=0"`
}

func (h *ProviderHandler) EmbedText(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, message)
		return
	}
	var req EmbedTextRequest
	if err := c.ShouldBindJSON(&req); err != nil || req.ModelID.validate(req.ProviderName, req.InstanceName, req.ModelName) != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid embedding request")
		return
	}
	response, code, err := h.modelProviderService.EmbedText(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user.ID, req.Texts, &models.APIConfig{Context: c.Request.Context(), ModelID: req.ModelID.binding, RegisteredModelID: req.ModelID.registered}, &models.EmbeddingConfig{Dimension: req.Dimension})
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Unable to embed texts")
		return
	}
	common.SuccessWithData(c, response, "success")
}

type RerankDocumentRequest struct {
	ModelID      modelSelectionID `json:"model_id"`
	ProviderName string           `json:"provider_name"`
	InstanceName string           `json:"instance_name"`
	ModelName    string           `json:"model_name"`
	Query        string           `json:"query" binding:"required"`
	Documents    []string         `json:"documents" binding:"required,min=1"`
	TopN         int              `json:"top_n" binding:"gte=0"`
}

func (h *ProviderHandler) RerankDocument(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, message)
		return
	}
	var req RerankDocumentRequest
	if err := c.ShouldBindJSON(&req); err != nil || req.ModelID.validate(req.ProviderName, req.InstanceName, req.ModelName) != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid rerank request")
		return
	}
	response, code, err := h.modelProviderService.RerankDocument(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user.ID, req.Query, req.Documents, &models.APIConfig{Context: c.Request.Context(), ModelID: req.ModelID.binding, RegisteredModelID: req.ModelID.registered}, &models.RerankConfig{TopN: req.TopN})
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Unable to rerank documents")
		return
	}
	common.SuccessWithData(c, response.Data, "success")
}
