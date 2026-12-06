package service

import (
	"multirag/internal/entity"
	"testing"
)

func TestExportMCPServerVariableDefaults(t *testing.T) {
	for _, vars := range []entity.JSONMap{nil, {}, {"tools": nil}, {"authorization_token": nil}} {
		projected := newExportMCPServerResponse(&entity.MCPServer{Name: "empty", Variables: vars}).MCPServers["empty"]
		tools, ok := projected.Tools.(map[string]any)
		token := any("")
		if _, exists := vars["authorization_token"]; exists {
			token = nil
		}
		if !ok || len(tools) != 0 || projected.AuthorizationToken != token {
			t.Fatal("export defaults lost absent vs explicit null")
		}
	}
}
