package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
)

// No service is installed. Bad windows must be rejected before any lookup.
func TestListPaginationStopsBeforeAccess(t *testing.T) {
	for _, tc := range []struct {
		name   string
		call   gin.HandlerFunc
		status int
		code   common.ErrorCode
	}{
		{"chat", (&ChatHandler{}).ListChats, 200, common.CodeArgumentError},
		{"sessions", (&ChatSessionHandler{}).ListChatSessions, 200, common.CodeArgumentError},
		{"datasets", (&DatasetsHandler{}).ListDatasets, 200, common.CodeArgumentError},
		{"documents", (&DocumentHandler{}).ListDatasetDocuments, 200, common.CodeArgumentError},
		{"ingestions", (&DatasetsHandler{}).ListIngestionLogs, 200, common.CodeArgumentError},
		{"memories", (&MemoryHandler{}).ListMemories, 200, common.CodeArgumentError},
		{"messages", (&MemoryHandler{}).GetMemoryMessages, 200, common.CodeArgumentError},
		{"connectors", (&ConnectorHandler{}).ListLogs, 200, common.CodeArgumentError},
		{"mcp", (&MCPHandler{}).ListMCPServers, 200, common.CodeArgumentError},
		{"searches", (&SearchHandler{}).ListSearches, 200, common.CodeArgumentError},
		{"chunks", (&ChunkHandler{}).ListChunks, 400, common.CodeArgumentError},
		{"files", (&FileHandler{}).ListFiles, 200, common.CodeParamError},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, query := range []string{"page_size=101", "page_size=0", "page=-1", "page=0", "page=1.0", "page_size=private-value", "page_size=", "page_size=2&page_size=2", "page=1&page=2", "page=9223372036854775807&page_size=100"} {
				out := httptest.NewRecorder()
				c, _ := gin.CreateTestContext(out)
				c.Request = httptest.NewRequest(http.MethodGet, "/?"+query, nil)
				c.Set("user", &entity.User{ID: "user"})
				c.Params = gin.Params{{Key: "chat_id", Value: "chat"}, {Key: "memory_id", Value: "memory"}, {Key: "dataset_id", Value: "dataset"}, {Key: "document_id", Value: "doc"}, {Key: "connector_id", Value: "connector"}}
				tc.call(c)
				var resp struct {
					Code    common.ErrorCode
					Message string
				}
				if json.Unmarshal(out.Body.Bytes(), &resp) != nil || out.Code != tc.status || resp.Code != tc.code || resp.Message == "" || strings.Contains(out.Body.String(), "private-value") {
					t.Fatalf("%s: %d %s", query, out.Code, out.Body.String())
				}
			}
		})
	}
}
