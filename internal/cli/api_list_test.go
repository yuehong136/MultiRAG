package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

func TestAPIListContracts(t *testing.T) {
	for _, tc := range []struct{ statement, path, field string }{
		{"LIST AGENTS;", "agents", "canvas"},
		{"LIST CHATS;", "chats", "chats"},
		{"LIST SEARCHES;", "searches", "search_apps"},
	} {
		t.Run(tc.path, func(t *testing.T) {
			client := NewMultiRAGClient("user")
			response := fmt.Sprintf(`{"retcode":0,"data":{"%s":[{"name":"one"}],"total":7}}`, tc.field)
			client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || r.URL.Path != "/api/v1/"+tc.path || r.Header.Get("Authorization") != "Bearer test-credential" {
					t.Error("list request contract")
				}
				fmt.Fprint(w, response)
			})
			app := newTestCLIWithClient(t, client)
			result, err := registryCommand(t, app, tc.statement)
			if err != nil {
				t.Fatal(err)
			}
			var got map[string]any
			if err := json.Unmarshal([]byte(renderUsage(t, result, OutputFormatJSON)), &got); err != nil || got["total"] != float64(7) || got[tc.field] == nil {
				t.Fatal("lost list or total", got, err)
			}
			for _, bad := range []string{`{"code":109,"message":"must-not-print"}`, `{"code":0,"data":{}}`, fmt.Sprintf(`{"code":0,"data":{"%s":[{}],"total":0}}`, tc.field), fmt.Sprintf(`{"code":0,"data":{"%s":[null],"total":1}}`, tc.field)} {
				response = bad
				if _, err := registryCommand(t, app, tc.statement); err == nil || strings.Contains(err.Error(), "must-not-print") {
					t.Fatal("invalid list accepted or diagnostic leaked")
				}
			}
		})
	}
}

func TestAPICommandBoundaries(t *testing.T) {
	for _, text := range []string{"LIST DOCUMENTS FROM DATASET 'id';", "LIST DATASET '' DOCUMENTS;", "DELETE KEY 'k';", "LIST CHATS; LIST DATASETS;", "LOGIN USER 'u' WITH PASSWORD 'p';", "LOGIN ADMIN 'u' PASSWORD 'p';"} {
		if _, err := NewParser(text).Parse(false); err == nil {
			t.Errorf("accepted %s", text)
		}
	}
	if _, err := NewParser("LOGIN USER 'u' PASSWORD 'p';").Parse(true); err == nil {
		t.Fatal("accepted user login in admin mode")
	}
	for text, kind := range map[string]string{"LIST DATASETS;": "api_list_datasets", "PING;": "api_ping_server"} {
		cmd, err := NewParser("BENCHMARK 1 2 " + text).Parse(false)
		if err != nil || cmd.Params["command"].(*Command).Type != kind {
			t.Fatal(text, err)
		}
	}
	if isSuccess(&Response{StatusCode: 200, Body: []byte(`{"code":109}`)}, "api_list_datasets") || !isSuccess(&Response{StatusCode: 200, Body: []byte(`{"retcode":0}`)}, "api_list_datasets") {
		t.Fatal("benchmark ignored business status")
	}
}
