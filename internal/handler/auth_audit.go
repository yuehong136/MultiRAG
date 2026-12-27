package handler

import (
	"net/http"
	"time"

	"multirag/internal/common"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

type authOperation struct {
	started time.Time
	name    string
	userID  string
	code    common.ErrorCode
}

func startAuthOperation(name string) *authOperation {
	return &authOperation{started: time.Now(), name: name, code: common.CodeServerError}
}

// A database error can contain statement parameters. Keep the business code
// and send only a public message for service failures.
func (op *authOperation) respondFailure(c *gin.Context, code common.ErrorCode, err error) {
	op.code = code
	message := code.Message()
	if code < common.CodeServerError {
		message = err.Error()
	}
	common.ResponseWithCodeData(c, code, false, message)
}

// Record only fixed fields and a verified identity. Request values, tokens
// and service errors can contain credentials. Logging cannot write a response.
func (op *authOperation) finish(c *gin.Context) {
	status := c.Writer.Status()
	outcome := "success"
	if status >= http.StatusInternalServerError || op.code >= common.CodeServerError {
		outcome = "error"
	} else if status >= http.StatusBadRequest || op.code != common.CodeSuccess {
		outcome = "denied"
	}
	common.Info("auth_operation", zap.Time("event_time", op.started.UTC()),
		zap.String("operation", op.name), zap.String("user_id", op.userID),
		zap.String("ip_address", c.RemoteIP()), zap.String("api_path", c.FullPath()),
		zap.String("http_method", c.Request.Method), zap.Int("http_status", status),
		zap.Int("error_code", int(op.code)), zap.String("outcome", outcome),
		zap.Int64("duration_ms", time.Since(op.started).Milliseconds()))
}
