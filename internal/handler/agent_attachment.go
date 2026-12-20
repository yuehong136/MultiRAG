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
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
	"multirag/internal/utility"
)

// DownloadAttachment reads generated documents. Runtime uploads use
// DownloadAgentFile and must pass their separate descriptor checks.
func (h *AgentHandler) DownloadAttachment(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	c.Header("X-Content-Type-Options", "nosniff")
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	id := c.Param("attachment_id")
	blob, err := h.fileService.DownloadAttachment(c.Request.Context(), user.ID, id)
	if errors.Is(err, service.ErrAgentFileUnavailable) {
		c.AbortWithStatus(http.StatusNotFound)
		return
	}
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Unable to download attachment.")
		return
	}
	ext := strings.TrimPrefix(strings.ToLower(strings.TrimSpace(c.DefaultQuery("ext", "markdown"))), ".")
	contentType := utility.CONTENT_TYPE_MAP[ext]
	if contentType == "" {
		contentType = "application/octet-stream"
	}
	c.Header("Content-Disposition", fmt.Sprintf(`attachment; filename="%s"; filename*=UTF-8''%s`, id, id))
	c.Data(http.StatusOK, contentType, blob)
}
