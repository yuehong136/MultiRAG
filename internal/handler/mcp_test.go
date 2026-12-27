package handler_test

import (
	docsvc "multirag/internal/service/document"

	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/entity"

	"strings"
	"testing"
	"time"
)

func TestGetMCPServerHTTP(t *testing.T) {
	f := newDatasetAPIFixture(t)
	f.serve(t, docsvc.NewDocumentService())
	secret := patchTestID()
	serverID := patchTestID()
	row := entity.MCPServer{ID: serverID, TenantID: f.owner, Name: "private", URL: "https://test.invalid/private?state=" + secret, ServerType: "streamable-http", Headers: entity.JSONMap{"Authorization": secret}, Variables: entity.JSONMap{"authorization_token": secret, "private_option": secret, "tools": map[string]any{"weather": map[string]any{"enabled": true}}}}
	missingVars := entity.MCPServer{ID: patchTestID(), TenantID: f.owner, Name: "defaults", URL: "https://test.invalid/mcp", ServerType: "sse"}
	if err := f.db.Create(&row).Error; err != nil {
		t.Fatal("private fixture setup failed")
	}
	if err := f.db.Create(&missingVars).Error; err != nil {
		t.Fatal("default fixture setup failed")
	}
	readback := func() string {
		var payload string
		if err := f.read.QueryRow("SELECT jsonb_agg(to_jsonb(m) ORDER BY id)::text FROM t_ai_mcp_server m").Scan(&payload); err != nil {
			t.Fatal("independent MCP readback failed")
		}
		return fmt.Sprintf("%x", sha256.Sum256([]byte(payload)))
	}
	before := readback()
	path := "/api/v1/mcp/servers/" + serverID
	f.request(t, "GET", path, "", "", 401, 401)
	for _, mode := range []string{"", "?mode=preview", "?mode=anything", "?mode=download"} {
		result := f.request(t, "GET", path+mode, f.ownerKey, "", 200, common.CodeSuccess)
		data := result["data"].(map[string]any)
		if result["message"] != "success" {
			t.Fatal("missing success envelope")
		}
		if mode == "?mode=download" {
			projected := data["mcpServers"].(map[string]any)["private"].(map[string]any)
			if len(projected) != 5 || projected["name"] != row.Name || projected["type"] != row.ServerType || projected["url"] != row.URL || projected["authorization_token"] != secret || projected["tools"].(map[string]any)["weather"] == nil {
				t.Fatal("private export mismatch")
			}
		} else {
			if len(data) != 12 || data["id"] != serverID || data["name"] != row.Name || data["description"] != nil || data["tenant_id"] != f.owner || data["headers"].(map[string]any)["Authorization"] != secret || data["variables"].(map[string]any)["private_option"] != secret {
				t.Fatal("private detail mismatch")
			}
			if _, err := time.Parse("2006-01-02T15:04:05", data["create_date"].(string)); err != nil {
				t.Fatal("creation date layout mismatch")
			}
		}
		for _, id := range []string{serverID, patchTestID()} {
			denied := f.request(t, "GET", "/api/v1/mcp/servers/"+id+mode, f.otherKey, "", 200, common.CodeDataError)
			encoded, err := json.Marshal(denied)
			if err != nil || strings.Contains(string(encoded), secret) || len(denied) != 2 || denied["message"] != "Cannot find MCP server "+id+" for user "+f.other {
				t.Fatal("foreign or missing MCP response mismatch")
			}
		}
	}
	defaults := f.request(t, "GET", "/api/v1/mcp/servers/"+missingVars.ID+"?mode=download", f.ownerKey, "", 200, 0)["data"].(map[string]any)["mcpServers"].(map[string]any)["defaults"].(map[string]any)
	if defaults["authorization_token"] != "" || len(defaults["tools"].(map[string]any)) != 0 {
		t.Fatal("export defaults missing")
	}
	if before != readback() {
		t.Fatal("MCP GET changed stored rows")
	}
	f.journal.Event("mcp-private-readback", map[string]any{"same_independent_sql_snapshot": true, "allowed_preview_and_export": true, "foreign_and_missing_response_has_data": false, "credential_values_logged": false})
	if err := f.db.Exec("ALTER TABLE t_ai_mcp_server RENAME TO unavailable_mcp").Error; err != nil {
		t.Fatal(err)
	}
	for _, mode := range []string{"", "?mode=download"} {
		failed := f.request(t, "GET", path+mode, f.ownerKey, "", 200, common.CodeExceptionError)
		if value, ok := failed["data"]; !ok || value != nil || failed["message"] != "Unable to read MCP server." {
			t.Fatal("exception response mismatch")
		}
	}
	if err := f.db.Exec("ALTER TABLE unavailable_mcp RENAME TO t_ai_mcp_server").Error; err != nil {
		t.Fatal(err)
	}
	if before != readback() {
		t.Fatal("MCP read failure changed private rows")
	}
	if _, err := f.read.Exec("UPDATE t_ai_user_tenants SET role='normal' WHERE user_id=$1", f.owner); err != nil {
		t.Fatal(err)
	}
	f.request(t, "GET", path+"?mode=download", f.ownerKey, "", 200, common.CodeDataError)
	var stored sql.NullString
	if f.read.QueryRow("SELECT variables->>'authorization_token' FROM t_ai_mcp_server WHERE id=$1", serverID).Scan(&stored) != nil || !stored.Valid || stored.String != secret {
		t.Fatal("stored private configuration changed")
	}
}
