package handler

import (
	"encoding/json"
	"fmt"
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
	"net/http"
	"strings"
)

func (h *ProviderHandler) AddModel(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, message)
		return
	}
	fields, err := objectRequest(c)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid model declaration")
		return
	}
	var requests []service.ModelRequest
	if batch, ok := fields["models"]; ok {
		for _, key := range []string{"model_name", "model_type", "model_types", "max_tokens", "max_dimension", "dimensions", "thinking", "extra"} {
			if _, mixed := fields[key]; mixed {
				common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Mixed model declaration shapes")
				return
			}
		}
		if err := json.Unmarshal(batch, &requests); err != nil || len(requests) == 0 || len(requests) > 100 {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Expected 1 to 100 model declarations")
			return
		}
		for _, field := range []struct{ key, route string }{{"provider_name", c.Param("provider_name")}, {"instance_name", c.Param("instance_name")}} {
			if raw, ok := fields[field.key]; ok {
				var value string
				if json.Unmarshal(raw, &value) != nil || value != field.route {
					common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid model target")
					return
				}
			}
		}
	} else {
		raw, _ := json.Marshal(fields)
		var request service.ModelRequest
		if err := json.Unmarshal(raw, &request); err != nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid model declaration")
			return
		}
		requests = []service.ModelRequest{request}
	}
	for i := range requests {
		if err := prepareCustomModelRequest(&requests[i], c.Param("provider_name"), c.Param("instance_name")); err != nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid model target or declaration")
			return
		}
	}
	models, code, err := h.modelProviderService.AddModel(c.Request.Context(), &service.AddModelRequest{ProviderName: c.Param("provider_name"), InstanceName: c.Param("instance_name"), Models: requests}, user.ID)
	if err != nil {
		message := err.Error()
		if code == common.CodeServerError {
			message = "Unable to add custom model"
		}
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	if _, batch := fields["models"]; batch {
		common.SuccessWithData(c, models, "success")
		return
	}
	common.SuccessWithData(c, models[0], "success")
}

func prepareCustomModelRequest(request *service.ModelRequest, provider, instance string) error {
	if request == nil || provider == "" || provider != strings.TrimSpace(provider) || instance == "" || instance != strings.TrimSpace(instance) {
		return fmt.Errorf("provider and instance are required")
	}
	if request.ProviderName != "" && request.ProviderName != provider || request.InstanceName != "" && request.InstanceName != instance {
		return fmt.Errorf("model declaration does not match route")
	}
	if request.ModelName == "" || request.ModelName != strings.TrimSpace(request.ModelName) || request.ModelTypes != nil && len(request.ModelTypes) == 0 || request.ModelTypes == nil && request.ModelType == "" {
		return fmt.Errorf("model name and type are required")
	}
	request.ProviderName, request.InstanceName = provider, instance
	return nil
}
