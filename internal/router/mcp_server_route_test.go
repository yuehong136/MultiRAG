package router

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/mcp"
	"multirag/internal/service"
	datasetsvc "multirag/internal/service/dataset"
)

func TestEmbeddedMCPRouteAndCatalog(t *testing.T) {
	f := newChatRESTFixture(t)
	active := "1"
	for _, actor := range []string{f.owner, f.Prefix + "other"} {
		if err := f.DB.Create(&entity.Knowledgebase{ID: "kb-" + actor, Name: actor, TenantID: actor, CreatedBy: actor, Permission: "me", EmbdID: "fixture", ParserConfig: entity.JSONMap{}, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := f.DB.Create(&entity.Chat{ID: "chat-" + actor, Name: &actor, TenantID: actor, PromptConfig: entity.JSONMap{}, LLMSetting: entity.JSONMap{}, KBIDs: entity.JSONSlice{}, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, mode := range []string{"default", "configured"} {
		t.Run(mode, func(t *testing.T) {
			r := *f.router
			if mode == "configured" {
				datasets := datasetsvc.NewDatasetService()
				datasets.Retrieval = service.NewChunkService()
				r.SetMCPServerHandler(handler.NewMCPServerHandler(datasets.ListMCPDatasets, service.NewChatService().ListMCPChats, datasets.MCPRetrieval))
			}
			configured := r.mcpServerHandler
			app := gin.New()
			r.Setup(app)
			if configured != nil && configured != r.mcpServerHandler {
				t.Fatal("router replaced the configured MCP service")
			}
			call := func(token, body string, want int) string {
				t.Helper()
				req := httptest.NewRequest(http.MethodPost, "/api/v1/mcp", strings.NewReader(body))
				if token != "" {
					req.Header.Set("Authorization", "Bearer "+token)
				}
				rec := httptest.NewRecorder()
				app.ServeHTTP(rec, req)
				if rec.Code != want {
					t.Fatalf("MCP HTTP %d, want %d", rec.Code, want)
				}
				if want == http.StatusOK {
					var reply mcp.JSONRPCResponse
					if rec.Header().Get("Cache-Control") != "no-store" || json.Unmarshal(rec.Body.Bytes(), &reply) != nil || reply.JSONRPC != mcp.JSONRPCVersion || string(reply.ID) != "1" || reply.Error != nil || reply.Result == nil {
						t.Fatal("invalid or cacheable MCP result")
					}
				}
				return rec.Body.String()
			}
			const list = `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`
			for _, invalid := range []string{"", "unknown", f.beta} {
				call(invalid, list, http.StatusUnauthorized)
			}
			if !strings.Contains(call(f.jwt, `{"jsonrpc":"2.0","id":1,"method":"initialize"}`, http.StatusOK), mcp.ServerName) {
				t.Fatal("missing MCP server identity")
			}
			inventory := call(f.key, list, http.StatusOK)
			for _, name := range []string{"multirag_retrieval", "list_chats", "list_datasets"} {
				if !strings.Contains(inventory, `"name":"`+name+`"`) {
					t.Fatalf("tool %s not registered", name)
				}
			}
			for tool, prefix := range map[string]string{"list_datasets": "kb-", "list_chats": "chat-"} {
				request := `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"` + tool + `"}}`
				for token, actor := range map[string]string{f.key: f.owner, f.foreign: f.Prefix + "other"} {
					var result struct{ Result mcp.CallToolResult }
					if json.Unmarshal([]byte(call(token, request, http.StatusOK)), &result) != nil || result.Result.IsError || len(result.Result.Content) != 1 {
						t.Fatalf("expected one %s result", tool)
					}
					var entry mcp.Entry
					if json.Unmarshal([]byte(result.Result.Content[0].Text), &entry) != nil || entry.ID != prefix+actor {
						t.Fatalf("%s escaped the authenticated catalog", tool)
					}
				}
			}
			other := "kb-" + f.Prefix + "other"
			denied := call(f.key, `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"multirag_retrieval","arguments":{"question":"lookup","dataset_ids":["`+other+`"]}}}`, http.StatusOK)
			if !strings.Contains(denied, `"isError":true`) || strings.Contains(denied, other) {
				t.Fatal("foreign retrieval must fail without revealing the dataset")
			}
			if call(f.key, `{"jsonrpc":"2.0","method":"notifications/initialized"}`, http.StatusAccepted) != "" {
				t.Fatal("notification returned a body")
			}
		})
	}
}
