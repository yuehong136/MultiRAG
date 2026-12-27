package handler_test

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"go.uber.org/zap/zapcore"
	"go.uber.org/zap/zaptest/observer"

	"multirag/internal/common"
	"multirag/internal/handler"
)

func observeAuthOperations(t *testing.T) *observer.ObservedLogs {
	t.Helper()
	core, entries := observer.New(zap.InfoLevel)
	old := common.Logger
	common.Logger = zap.New(core)
	t.Cleanup(func() { common.Logger = old })
	return entries
}

func checkAuthOperation(t *testing.T, logs *observer.ObservedLogs, path, userID, outcome string, status int, code common.ErrorCode, secrets ...string) {
	t.Helper()
	events := logs.FilterMessage("auth_operation").All()
	logs.TakeAll()
	if len(events) != 1 {
		t.Fatalf("got %d auth events", len(events))
	}
	fields := events[0].ContextMap()
	operation := "login"
	if path == "/api/v1/auth/logout" {
		operation = "logout"
	}
	if fields["user_id"] != userID || fields["outcome"] != outcome || fields["api_path"] != path || fields["http_method"] != "POST" || fields["operation"] != operation || fields["http_status"] != int64(status) || fields["error_code"] != int64(code) {
		t.Fatalf("unexpected auth event for %s (%s)", path, outcome)
	}
	stamp, ok := fields["event_time"].(time.Time)
	ms, valid := fields["duration_ms"].(int64)
	if !ok || stamp.IsZero() || !valid || ms < 0 || fields["ip_address"] != "127.0.0.1" {
		t.Fatal("invalid event time or peer address")
	}
	raw, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	for _, secret := range secrets {
		if strings.Contains(string(raw), secret) {
			t.Fatal("auth log contains untrusted request data")
		}
	}
}

type failedAuditSink struct{}

func (failedAuditSink) Write([]byte) (int, error) { return 0, errors.New("audit unavailable") }

func TestAuthOperationRejectsOnce(t *testing.T) {
	entries := observeAuthOperations(t)
	app := gin.New()
	users := handler.NewUserHandler(nil)
	app.POST("/api/v1/auth/login", users.Login)
	app.POST("/legacy", users.LoginByEmail)
	app.POST("/api/v1/auth/logout", handler.NewAuthHandler().AuthMiddleware(), users.Logout)
	app.POST("/other", handler.NewAuthHandler().AuthMiddleware(), users.Logout)
	send := func(path string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path+"?token=hidden-secret", strings.NewReader("{\"hidden-secret\":"))
		req.RemoteAddr = "127.0.0.1:1234"
		req.Header.Set("X-Forwarded-For", "192.0.2.1")
		res := httptest.NewRecorder()
		app.ServeHTTP(res, req)
		return res
	}
	for _, path := range []string{"/api/v1/auth/login", "/legacy"} {
		res := send(path)
		if res.Code != 200 || !json.Valid(res.Body.Bytes()) {
			t.Fatal("invalid login error response")
		}
		checkAuthOperation(t, entries, path, "", "denied", 200, common.CodeBadRequest, "hidden-secret", "192.0.2.1")
	}
	res := send("/api/v1/auth/logout")
	if res.Code != 401 || !json.Valid(res.Body.Bytes()) {
		t.Fatal("invalid logout error response")
	}
	checkAuthOperation(t, entries, "/api/v1/auth/logout", "", "denied", 401, common.CodeUnauthorized, "hidden-secret", "192.0.2.1")
	send("/other")
	if entries.FilterMessage("auth_operation").Len() != 0 {
		t.Fatal("unrelated route audited as logout")
	}
	common.Logger = zap.New(zapcore.NewCore(zapcore.NewJSONEncoder(zap.NewProductionEncoderConfig()), zapcore.AddSync(failedAuditSink{}), zap.InfoLevel), zap.ErrorOutput(zapcore.AddSync(io.Discard)))
	if got := send("/api/v1/auth/logout"); got.Code != res.Code || got.Body.String() != res.Body.String() {
		t.Fatal("audit failure changed the logout response")
	}
}
