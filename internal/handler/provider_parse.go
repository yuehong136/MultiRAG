package handler

import (
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity/models"
)

type ParseFileRequest struct {
	mediaIdentity
	Content *string `json:"content"`
	URL     *string `json:"url"`
}

func (h *ProviderHandler) ParseFile(c *gin.Context) {
	var req ParseFileRequest
	user, ok := bindMedia(c, &req)
	if !ok {
		return
	}
	if err := req.ModelID.validate(req.ProviderName, req.InstanceName, req.ModelName); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
		return
	}
	if (req.Content == nil) == (req.URL == nil) {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "provide content or URL exclusively")
		return
	}
	var content []byte
	var documentURL string
	if req.Content != nil {
		var err error
		content, err = models.DecodeMediaData(*req.Content)
		if err != nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
			return
		}
	} else {
		documentURL = *req.URL
	}
	result, code, err := h.modelProviderService.ParseFile(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user, content, documentURL, &models.APIConfig{Context: c.Request.Context(), ModelID: req.ModelID.binding, RegisteredModelID: req.ModelID.registered})
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}

func (h *ProviderHandler) ListTasks(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	result, code, err := h.modelProviderService.ListProviderTasks(c.Request.Context(), c.Param("provider_name"), c.Param("instance_name"), user.ID, &models.APIConfig{Context: c.Request.Context()})
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}

func (h *ProviderHandler) ShowTask(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	result, code, err := h.modelProviderService.ShowProviderTask(c.Request.Context(), c.Param("provider_name"), c.Param("instance_name"), c.Param("task_id"), user.ID, &models.APIConfig{Context: c.Request.Context()})
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}
