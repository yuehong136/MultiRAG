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
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
	"multirag/internal/utility"
)

type attachmentRequestMetadata struct {
	ContentType string
	Ext         string
	Filename    string
}

func attachmentRequestMeta(c *gin.Context) attachmentRequestMetadata {
	contentType, ext := utility.ResolveAttachmentContentType(c.Query("ext"), c.Query("mime_type"))
	filename := strings.TrimSpace(c.Query("filename"))
	if filename == "" {
		filename = c.Param("attachment_id")
	}
	return attachmentRequestMetadata{ContentType: contentType, Ext: ext, Filename: utility.SanitizeContentDispositionFilename(filename)}
}

// DownloadAttachment reads generated documents. Runtime uploads use
// DownloadAgentFile and must pass their separate descriptor checks.
func (h *AgentHandler) DownloadAttachment(c *gin.Context) {
	h.streamAgentAttachment(c, strings.EqualFold(strings.TrimSpace(c.Query("disposition")), "inline"))
}

func (h *AgentHandler) PreviewAttachment(c *gin.Context) {
	h.streamAgentAttachment(c, true)
}

func (h *AgentHandler) streamAgentAttachment(c *gin.Context, inline bool) {
	c.Header("Cache-Control", "no-store")
	c.Header("X-Content-Type-Options", "nosniff")
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	id := c.Param("attachment_id")
	var blob []byte
	var err error
	if c.GetBool("bot_beta") {
		blob, err = h.fileService.DownloadSharedAttachment(c.Request.Context(), user.ID, c.Query("agent_id"), c.Query("session_id"), id)
	} else {
		blob, err = h.fileService.DownloadAttachment(c.Request.Context(), user.ID, id)
	}
	if errors.Is(err, service.ErrAgentFileUnavailable) {
		c.AbortWithStatus(http.StatusNotFound)
		return
	}
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Unable to download attachment.")
		return
	}
	meta := attachmentRequestMeta(c)
	if inline {
		utility.SetPreviewFileResponseHeaders(c.Writer.Header(), meta.ContentType, meta.Ext, meta.Filename)
	} else {
		utility.SetDownloadFileResponseHeaders(c.Writer.Header(), meta.ContentType, meta.Ext, meta.Filename)
	}
	c.Data(http.StatusOK, meta.ContentType, blob)
}
