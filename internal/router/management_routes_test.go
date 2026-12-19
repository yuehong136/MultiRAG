package router

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/handler"
)

func TestManagementRouteAuthentication(t *testing.T) {
	mode := gin.Mode()
	gin.SetMode(gin.TestMode)
	t.Cleanup(func() { gin.SetMode(mode) })
	engine := gin.New()
	r := &Router{authHandler: handler.NewAuthHandler()}
	r.SetModelHandler(handler.NewModelHandler(nil))
	r.Setup(engine)
	handlers := make(map[string]string)
	for _, route := range engine.Routes() {
		handlers[route.Method+" "+route.Path] = route.Handler
	}
	const instance = "/providers/:provider_name/instances/:instance_name"
	const documents = "/datasets/:dataset_id/documents"
	const chunks = documents + "/:document_id/chunks"
	for _, tc := range []struct{ method, route, handler string }{
		{"GET", "/chat-channels", "ListChatChannel"},
		{"POST", "/chat-channels", "CreateChatChannel"},
		{"GET", "/chat-channels/:channel_id", "GetChatChannel"},
		{"PATCH", "/chat-channels/:channel_id", "UpdateChatChannel"},
		{"DELETE", "/chat-channels/:channel_id", "DeleteChatChannel"},
		{"GET", "/chats", "ListChats"},
		{"DELETE", "/chats", "BulkDeleteChats"},
		{"DELETE", "/chats/:chat_id", "DeleteChat"},
		{"GET", "/system/variables", "ListVariables"},
		{"GET", "/system/variables/*var_name", "ShowVariable"},
		{"PUT", "/system/variables", "SetVariable"},
		{"GET", "/system/environments", "ListEnvironments"},
		{"GET", "/system/config/log", "GetLogLevel"},
		{"PUT", "/system/config/log", "SetLogLevel"},
		{"GET", "/all-models", "ListAllModels"},
		{"GET", "/all-models/*model_name", "ShowModel"},
		{"GET", "/providers", "ListProviders"},
		{"PUT", "/providers", "AddProvider"},
		{"GET", instance + "/connection", "CheckInstanceConnection"},
		{"POST", "/providers/:provider_name/connection", "CheckConnection"},
		{"PUT", instance, "AlterProviderInstance"},
		{"PATCH", instance + "/models/*model_name", "AlterModel"},
		{"POST", instance + "/models", "AddModel"},
		{"GET", "/datasets/tags/aggregation", "AggregateTags"},
		{"GET", chunks, "ListChunks"},
		{"PATCH", chunks, "SwitchChunks"},
		{"GET", chunks + "/:chunk_id", "Get"},
		{"PATCH", chunks + "/:chunk_id", "UpdateChunk"},
		{"DELETE", chunks, "RemoveChunks"},
		{"POST", documents + "/batch-update-status", "BatchUpdateDocumentStatus"},
	} {
		path := "/api/v1" + tc.route
		key := tc.method + " " + path
		if got := handlers[key]; !strings.HasSuffix(got, "."+tc.handler+"-fm") {
			t.Errorf("%s dispatched to %q, want %s", key, got, tc.handler)
			continue
		}
		parts := strings.Split(path, "/")
		for i, part := range parts {
			if strings.HasPrefix(part, ":") || strings.HasPrefix(part, "*") {
				parts[i] = "test"
			}
		}
		w := httptest.NewRecorder()
		engine.ServeHTTP(w, httptest.NewRequest(tc.method, strings.Join(parts, "/"), nil))
		if w.Code != http.StatusUnauthorized {
			t.Errorf("unauthenticated %s returned %d", key, w.Code)
		}
	}
	if got := handlers["GET /api/v1/searchbots/detail"]; !strings.HasSuffix(got, ".SearchbotDetail-fm") {
		t.Errorf("shared search detail missing beta handler: %q", got)
	}
	for _, path := range []string{"/v1/dialog/rm", "/v1/chunk/list", "/api/v1/chunk/update"} {
		w := httptest.NewRecorder()
		engine.ServeHTTP(w, httptest.NewRequest(http.MethodPost, path, nil))
		if w.Code != http.StatusNotFound {
			t.Errorf("retired POST %s returned %d", path, w.Code)
		}
	}
}
