package router

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/handler"
)

func TestPublicRuntimeLanguage(t *testing.T) {
	gin.SetMode(gin.ReleaseMode)
	app := gin.New()
	r := &Router{authHandler: handler.NewAuthHandler(), systemHandler: handler.NewSystemHandler(nil)}
	r.Setup(app)
	w := httptest.NewRecorder()
	app.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/api/v1/language", nil))
	var body struct {
		Code    *int
		Message string
		Data    map[string]string
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != http.StatusOK || body.Code == nil ||
		*body.Code != 0 || body.Message != "success" || body.Data["language"] != "go" || len(body.Data) != 1 {
		t.Fatalf("anonymous language response %d %s", w.Code, w.Body.String())
	}
	post := httptest.NewRecorder()
	app.ServeHTTP(post, httptest.NewRequest(http.MethodPost, "/api/v1/language", nil))
	if post.Code != http.StatusNotFound && post.Code != http.StatusMethodNotAllowed {
		t.Fatalf("unexpected write route %d", post.Code)
	}
}

func TestCLIAPIRouteScope(t *testing.T) {
	gin.SetMode(gin.ReleaseMode)
	app := gin.New()
	r := &Router{authHandler: handler.NewAuthHandler()}
	r.Setup(app)
	routes := map[string]string{}
	for _, route := range app.Routes() {
		routes[route.Method+" "+route.Path] = route.Handler
	}
	for _, key := range []string{"GET /api/v1/system/ping", "GET /api/v1/system/config", "GET /api/v1/system/version", "POST /api/v1/auth/login", "POST /api/v1/users", "GET /api/v1/auth/login/channels"} {
		if routes[key] == "" {
			t.Fatal("missing public contract", key)
		}
	}
	if !strings.HasSuffix(routes["POST /api/v1/auth/login"], ".Login-fm") {
		t.Fatal("REST login must retain current username/JWT policy")
	}
	if !strings.HasSuffix(routes["POST /api/v1/datasets/:dataset_id/documents/stop"], ".StopParseDocuments-fm") {
		t.Fatal("document stop must use the lifecycle cancellation handler")
	}
	for route, method := range map[string]string{
		"POST /api/v1/searchbots/related_questions":         "(*SearchbotHandler).Handle-fm",
		"GET /api/v1/agents/:agent_id/versions":             ".ListAgentVersions-fm",
		"GET /api/v1/agents/:agent_id/versions/:version_id": ".GetAgentVersion-fm",
		"POST /api/v1/agents/:agent_id/upload":              ".UploadAgentFile-fm",
		"GET /api/v1/agents/templates":                      ".ListTemplates-fm",
		"GET /api/v1/agents/prompts":                        ".GetPrompts-fm",
		"GET /api/v1/datasets/:dataset_id/metadata/summary": ".MetadataSummaryByDataset-fm",
		"PUT /api/v1/agents/:agent_id/tags":                 ".UpdateAgentTags-fm",
		"POST /api/v1/mcp/servers/import":                   ".ImportMCPServers-fm",
		"POST /api/v1/mcp/servers/:mcp_id/test":             ".TestMCPServer-fm",
		"GET /api/v1/mcp/servers/:mcp_id/tools":             ".GetMCPServerTools-fm",
	} {
		if !strings.HasSuffix(routes[route], method) {
			t.Fatalf("agent route %s must bind %s", route, method)
		}
	}
	for _, entry := range [][2]string{{"GET", "/api/v1/agents/id/versions"}, {"GET", "/api/v1/agents/id/versions/version"}, {"POST", "/api/v1/agents/id/upload"}, {"POST", "/api/v1/searchbots/related_questions"}, {"GET", "/api/v1/agents/templates"}, {"PUT", "/api/v1/agents/id/tags"}, {"POST", "/api/v1/mcp/servers/import"}, {"POST", "/api/v1/mcp/servers/id/test"}, {"GET", "/api/v1/mcp/servers/id/tools"}} {
		w := httptest.NewRecorder()
		app.ServeHTTP(w, httptest.NewRequest(entry[0], entry[1], strings.NewReader(`{}`)))
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("%s %s status %d", entry[0], entry[1], w.Code)
		}
	}
	for _, key := range []string{"POST /v1/user/login", "POST /v1/user/register", "GET /v1/system/ping", "POST /api/v1/chunk/retrieval_test",
		"GET /api/v1/authors/:author_id/documents", "POST /v1/kb/update", "GET /v1/kb/detail",
		"GET /v1/kb/tags", "GET /v1/kb/get_meta", "GET /v1/kb/basic_info", "GET /v1/kb/:kb_id/tags",
		"POST /v1/kb/:kb_id/rename_tag", "GET /v1/kb/:kb_id/knowledge_graph", "DELETE /v1/kb/:kb_id/knowledge_graph",
	} {
		if routes[key] != "" {
			t.Fatal("obsolete public route", key)
		}
	}
	for _, path := range []string{"/api/v1/system/configs", "/v1/system/configs"} {
		for _, auth := range []string{"", "Bearer obsolete"} {
			w := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodGet, path, nil)
			if auth != "" {
				req.Header.Set("Authorization", auth)
			}
			app.ServeHTTP(w, req)
			if w.Code != http.StatusNotFound {
				t.Fatalf("retired %s returned %d", path, w.Code)
			}
		}
	}
	for _, entry := range [][2]string{{"POST", "/api/v1/auth/logout"}, {"POST", "/api/v1/tenant/metadata_store"}, {"POST", "/api/v1/tenant/chunk_store"}, {"POST", "/api/v1/datasets/search"}, {"GET", "/api/v1/datasets/id"}, {"POST", "/api/v1/datasets/id/documents/stop"}, {"POST", "/api/v1/audio/transcriptions"}, {"POST", "/api/v1/audio/speech"}, {"POST", "/api/v1/file/ocr"}, {"POST", "/api/v1/document/set_meta"}} {
		w := httptest.NewRecorder()
		app.ServeHTTP(w, httptest.NewRequest(entry[0], entry[1], strings.NewReader(`{}`)))
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("%s %s status %d", entry[0], entry[1], w.Code)
		}
	}
}

func TestProtectedResourceDispatch(t *testing.T) {
	gin.SetMode(gin.ReleaseMode)
	app := gin.New()
	var matched string
	app.Use(func(c *gin.Context) { matched = c.HandlerName() })
	r := &Router{authHandler: handler.NewAuthHandler()}
	r.Setup(app)
	for route, method := range map[string]string{
		"GET /system/tokens":                      "ListAPIKeys",
		"POST /system/tokens":                     "CreateKey",
		"DELETE /system/tokens/id":                "DeleteKey",
		"GET /system/keys":                        "ListAPIKeys",
		"POST /system/keys":                       "CreateKey",
		"DELETE /system/keys/id":                  "DeleteKey",
		"GET /datasets/tags/aggregation":          "AggregateTags",
		"GET /datasets/kb/tags":                   "ListTags",
		"PUT /datasets/kb/tags":                   "RenameTag",
		"DELETE /datasets/kb/tags":                "RemoveTags",
		"DELETE /datasets/kb/index":               "DeleteIndex",
		"DELETE /datasets/kb/graph":               "DeleteIndex",
		"DELETE /datasets/kb/raptor":              "DeleteIndex",
		"DELETE /datasets/kb/mindmap":             "DeleteIndex",
		"POST /datasets/kb/embedding/check":       "CheckEmbedding",
		"GET /chats/conversation/sessions":        "ListChatSessions",
		"GET /chats/conversation/sessions/item":   "GetSession",
		"PATCH /chats/conversation/sessions/item": "UpdateSession",
		"GET /datasets/ingestion/tasks":           "ListIngestionTasks",
		"POST /documents/upload":                  "UploadInfo",
		"POST /documents/ingest":                  "Ingest",
		"POST /datasets/kb/metadata/update":       "MetadataBatchUpdate",
		"PATCH /datasets/kb/documents/metadatas":  "UpdateDocumentMetadatas",
		"PATCH /datasets/kb/documents/id":         "UpdateDatasetDocument",
		"DELETE /datasets/kb/documents":           "DeleteDocuments",
		"DELETE /datasets/kb/chunks":              "StopParsing",
		"DELETE /datasets/kb/documents/id/chunks": "RemoveChunks",
	} {
		verb, path, _ := strings.Cut(route, " ")
		w := httptest.NewRecorder()
		matched = ""
		app.ServeHTTP(w, httptest.NewRequest(verb, "/api/v1"+path, nil))
		if w.Code != http.StatusUnauthorized || !strings.HasSuffix(matched, "."+method+"-fm") {
			t.Errorf("%s matched %q (HTTP %d), want %s with authentication", route, matched, w.Code, method)
		}
	}

	w := httptest.NewRecorder()
	app.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/api/v1/datasets/kb/embedding", nil))
	if w.Code != http.StatusNotFound {
		t.Errorf("retired dataset embedding endpoint returned HTTP %d", w.Code)
	}
}

func TestRouterSetupRegistersChatbotInfoOnce(t *testing.T) {
	gin.SetMode(gin.TestMode)

	engine := gin.New()
	r := &Router{
		authHandler: handler.NewAuthHandler(),
		botHandler:  handler.NewBotHandler(nil),
	}
	r.Setup(engine)

	resp := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/api/v1/chatbots/dialog-1/info", nil)
	engine.ServeHTTP(resp, req)

	if resp.Code == http.StatusNotFound {
		t.Fatalf("GET /api/v1/chatbots/:dialog_id/info returned 404; ChatbotInfo route is not registered")
	}
	var body struct {
		Code common.ErrorCode `json:"code"`
	}
	if err := json.Unmarshal(resp.Body.Bytes(), &body); err != nil {
		t.Fatalf("failed to decode response body: %v", err)
	}
	if resp.Code != http.StatusOK || body.Code != common.CodeDataError || resp.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("status=%d body=%s; want beta auth middleware to handle registered ChatbotInfo route", resp.Code, resp.Body.String())
	}
}

func TestRequiredRouteBindings(t *testing.T) {
	engine := gin.New()
	r := &Router{authHandler: handler.NewAuthHandler()}
	r.Setup(engine)
	routes := map[string][]string{}
	for _, route := range engine.Routes() {
		key := route.Method + " " + route.Path
		routes[key] = append(routes[key], route.Handler)
	}
	for key, method := range map[string]string{
		"GET /api/v1/pipelines":                            ".ListPipelines",
		"GET /api/v1/pipelines/:id":                        ".GetPipeline",
		"GET /api/v1/components":                           "(*ComponentsHandler).Get-fm",
		"POST /api/v1/mcp":                                 "(*MCPServerHandler).HandleMCP-fm",
		"POST /api/v1/chatbots/:dialog_id/completions":     "(*BotHandler).ChatbotCompletion-fm",
		"GET /api/v1/chatbots/:dialog_id/info":             "(*BotHandler).ChatbotInfo-fm",
		"GET /api/v1/agentbots/:agent_id/inputs":           "(*BotHandler).AgentbotInputs-fm",
		"POST /api/v1/agentbots/:agent_id/completions":     "(*BotHandler).AgentbotCompletion-fm",
		"GET /api/v1/agentbots/:agent_id/logs/:message_id": "(*BotHandler).GetAgentbotLogs-fm",
	} {
		if handlers := routes[key]; len(handlers) != 1 || !strings.HasSuffix(handlers[0], method) {
			t.Errorf("%s requires one binding to %s, got %v", key, method, handlers)
		}
	}
	for _, endpoint := range []string{
		"POST /api/v1/chatbots/dialog/completions",
		"GET /api/v1/chatbots/dialog/info",
		"GET /api/v1/agentbots/agent/inputs",
		"POST /api/v1/agentbots/agent/completions",
		"GET /api/v1/agentbots/agent/logs/message",
	} {
		verb, path, _ := strings.Cut(endpoint, " ")
		req := httptest.NewRequest(verb, path, nil)
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, req)
		var body struct{ Code common.ErrorCode }
		if rec.Code != http.StatusOK || rec.Header().Get("Cache-Control") != "no-store" ||
			json.Unmarshal(rec.Body.Bytes(), &body) != nil || body.Code != common.CodeDataError {
			t.Errorf("%s must reject anonymous bot access with the uncached beta response, got HTTP %d", endpoint, rec.Code)
		}
	}
}

func TestDefaultBotRouteAccess(t *testing.T) {
	f := newChatRESTFixture(t)
	title, active := "Shared dialog", "1"
	dialog := &entity.Chat{ID: f.Prefix, Name: &title, TenantID: f.owner, Status: &active, LLMID: "fixture", PromptConfig: entity.JSONMap{}, LLMSetting: entity.JSONMap{}, KBIDs: entity.JSONSlice{}}
	if err := f.DB.Create(dialog).Error; err != nil {
		t.Fatal(err)
	}
	call := f.serve(t)
	endpoint := "chatbots/" + dialog.ID + "/info"
	for _, credential := range []string{f.key, f.foreign} {
		call(http.MethodGet, endpoint, credential, "", false)
	}
	for _, credential := range []string{f.beta, f.jwt} {
		info := call(http.MethodGet, endpoint, credential, "", true).(map[string]any)
		if info["title"] != title {
			t.Fatal("bot route did not resolve the requested dialog")
		}
	}
}
