package handler

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
)

func (h *DatasetsHandler) ListMetadataFlattened(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	query := c.Request.URL.Query()["dataset_ids"]
	if len(query) != 1 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "one dataset_ids query parameter is required")
		return
	}
	result, code, err := h.datasetsService.FlattenMetadata(c.Request.Context(), strings.Split(query[0], ","), user.ID, h.documentEngine())
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}

func (h *DatasetsHandler) RemoveTags(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var request struct {
		Tags []string `json:"tags"`
	}
	decoder := json.NewDecoder(http.MaxBytesReader(c.Writer, c.Request.Body, 1024*1024))
	opening, err := decoder.Token()
	if err != nil || opening != json.Delim('{') {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "one tags object is required")
		return
	}
	key, err := decoder.Token()
	if err != nil || key != "tags" || decoder.Decode(&request.Tags) != nil || decoder.More() || len(request.Tags) == 0 || len(request.Tags) > 100 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "tags must contain between 1 and 100 distinct non-empty strings")
		return
	}
	if closing, err := decoder.Token(); err != nil || closing != json.Delim('}') {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "invalid tags object")
		return
	}
	var trailing any
	if decoder.Decode(&trailing) != io.EOF {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "unexpected trailing JSON")
		return
	}
	seen := map[string]bool{}
	for _, tag := range request.Tags {
		if strings.TrimSpace(tag) == "" || seen[tag] {
			common.ResponseWithCodeData(c, common.CodeDataError, nil, "tags must be distinct non-empty strings")
			return
		}
		seen[tag] = true
	}
	dataset, code, err := h.datasetsService.GetDataset(c.Request.Context(), c.Param("dataset_id"), user.ID)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	id, _ := dataset["id"].(string)
	tenant, _ := dataset["tenant_id"].(string)
	if id == "" || tenant == "" {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "authorized dataset identity is missing")
		return
	}
	store := h.documentEngine()
	if store == nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "document engine is not initialized")
		return
	}
	// Validate the complete request before the first mutation. Storage errors remain visible.
	for _, tag := range request.Tags {
		if err := store.UpdateChunks(c.Request.Context(), map[string]any{"kb_id": id, "tag_kwd": tag}, map[string]any{"remove": map[string]any{"tag_kwd": tag}}, fmt.Sprintf("multirag_%s", tenant), id); err != nil {
			common.ResponseWithCodeData(c, common.CodeServerError, nil, err.Error())
			return
		}
	}

	common.SuccessWithData(c, true, "success")
}

func (h *DatasetsHandler) GetMetadataConfig(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	result, code, err := h.datasetsService.GetMetadataConfig(c.Request.Context(), c.Param("dataset_id"), user.ID)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}
func (h *DatasetsHandler) UpdateMetadataConfig(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req service.MetadataConfigRequest
	if bindObjectJSON(c, &req) != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid metadata configuration.")
		return
	}
	result, code, err := h.datasetsService.UpdateMetadataConfig(c.Request.Context(), c.Param("dataset_id"), user.ID, req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}
