package handler

import (
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
	"net/http"
)

func (h *ConnectorHandler) StartGoogleWebOAuth(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var request service.StartGoogleWebOAuthRequest
	if bindObjectRequest(c, &request) != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid OAuth request")
		return
	}
	source, valid := connectorOAuthSourceQuery(c)
	if !valid {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "One Google source is required")
		return
	}
	result, code, err := h.connectorService.StartGoogleWebOAuth(c.Request.Context(), user.ID, source, &request)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Unable to start connector authorization")
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}

func (h *ConnectorHandler) PollGoogleWebOAuthResult(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var request service.PollGoogleWebOAuthResultRequest
	if bindObjectRequest(c, &request) != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid OAuth result request")
		return
	}
	source, valid := connectorOAuthSourceQuery(c)
	if !valid {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "One Google source is required")
		return
	}
	result, code, err := h.connectorService.PollGoogleWebOAuthResult(c.Request.Context(), user.ID, source, &request)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Unable to read connector authorization")
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}

func (h *ConnectorHandler) GoogleDriveWebOAuthCallback(c *gin.Context) {
	h.webOAuthCallback(c, "google-drive")
}
func (h *ConnectorHandler) GmailWebOAuthCallback(c *gin.Context) {
	h.webOAuthCallback(c, "gmail")
}
func (h *ConnectorHandler) StartBoxWebOAuth(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var request service.StartBoxWebOAuthRequest
	if bindObjectRequest(c, &request) != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid OAuth request")
		return
	}
	result, code, err := h.connectorService.StartBoxWebOAuth(c.Request.Context(), user.ID, &request)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Unable to start connector authorization")
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}

func (h *ConnectorHandler) PollBoxWebOAuthResult(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var request service.PollBoxWebOAuthResultRequest
	if bindObjectRequest(c, &request) != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid OAuth result request")
		return
	}
	result, code, err := h.connectorService.PollBoxWebOAuthResult(c.Request.Context(), user.ID, &request)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Unable to read connector authorization")
		return
	}
	common.ResponseWithCodeData(c, code, result, "success")
}

func (h *ConnectorHandler) BoxWebOAuthCallback(c *gin.Context) {
	h.webOAuthCallback(c, "box")
}

func (h *ConnectorHandler) webOAuthCallback(c *gin.Context, source string) {
	c.Header("Cache-Control", "no-store")
	c.Header("X-Content-Type-Options", "nosniff")
	c.Header("Referrer-Policy", "no-referrer")
	c.Header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
	state, oauthError, code := c.Query("state"), c.Query("error"), c.Query("code")
	for _, key := range []string{"state", "error", "code"} {
		if len(c.Request.URL.Query()[key]) > 1 {
			state = ""
			break
		}
	}
	var html string
	if source == "box" {
		html = h.connectorService.BoxWebOAuthCallback(c.Request.Context(), state, oauthError, code)
	} else {
		html = h.connectorService.GoogleWebOAuthCallback(c.Request.Context(), source, state, oauthError, code)
	}
	c.Data(http.StatusOK, "text/html; charset=utf-8", []byte(html))
}

func connectorOAuthSourceQuery(c *gin.Context) (string, bool) {
	sources := c.Request.URL.Query()["source"]
	if len(sources) != 1 || sources[0] != "google-drive" && sources[0] != "gmail" {
		return "", false
	}
	return sources[0], true
}
