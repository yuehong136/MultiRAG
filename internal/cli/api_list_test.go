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
			response := fmt.Sprintf(`{"code":0,"data":{"%s":[{"id":"one","name":"one"}],"total":1}}`, tc.field)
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
			if err := json.Unmarshal([]byte(renderUsage(t, result, OutputFormatJSON)), &got); err != nil || got["total"] != float64(1) || got[tc.field] == nil {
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

func TestAPIListReadsEveryServerWindow(t *testing.T) {
	for _, tc := range []struct{ path, rows, count string }{
		{"agents", "canvas", "total"}, {"chats", "chats", "total"}, {"searches", "search_apps", "total"}, {"memories", "memory_list", "total_count"}, {"datasets", "", "total_datasets"},
	} {
		t.Run(tc.path, func(t *testing.T) {
			page := 0
			c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
				page++
				if r.Method != "GET" || r.URL.Path != "/api/v1/"+tc.path || r.URL.Query().Get("page") != fmt.Sprint(page) || r.URL.Query().Get("page_size") != "100" || r.Header.Get("Authorization") != "Bearer owned" {
					t.Error("request lost its window or owner", r.URL)
				}
				rows := []map[string]any{}
				for i := (page - 1) * 100; i < min(page*100, 103); i++ {
					rows = append(rows, map[string]any{"name": fmt.Sprint(i), "id": fmt.Sprintf("%032x", i+1), "avatar": "large", "private": "omit"})
				}
				payload := map[string]any{"code": 0, "data": map[string]any{tc.rows: rows, tc.count: 103}}
				if tc.rows == "" {
					payload["data"] = rows
					payload[tc.count] = 103
				}
				if err := json.NewEncoder(w).Encode(payload); err != nil {
					t.Error(err)
				}
			})
			res, err := c.ExecuteUserCommand(NewCommand("api_list_" + tc.path))
			if err != nil || page != 2 {
				t.Fatal("incomplete catalog", page, err)
			}
			var rows []map[string]any
			switch data := res.(type) {
			case *CommonResponse:
				rows = data.Data
				if rows[0]["avatar"] != nil {
					t.Fatal("avatar escaped projection")
				}
			case *ListMemoriesResponse:
				rows = data.MemoryList
				if rows[0]["private"] != nil || *data.TotalCount != 103 {
					t.Fatal("invalid memory projection")
				}
			case *ListAgentsResponse:
				rows = data.Canvas
			case *ListChatsResponse:
				rows = data.Chats
			case *ListSearchesResponse:
				rows = data.SearchApps
			default:
				t.Fatalf("unexpected result %T", data)
			}
			if len(rows) != 103 || rows[102]["name"] != "102" {
				t.Fatal("lost rows")
			}
		})
	}
}

func TestAPIListRejectsBrokenSecondWindow(t *testing.T) {
	for _, body := range []string{
		`{"code":0,"data":[],"total_datasets":2}`,
		`{"code":0,"data":[{"id":"a"}],"total_datasets":2}`,
		`{"code":0,"data":[{"id":"b"}],"total_datasets":3}`,
		`{"code":0,"data":[{"id":"b"}],"total":2}`,
		`{"retcode":0,"data":[{"id":"b"}],"total_datasets":2}`,
		`{"code":109,"message":"denied"}`,
	} {
		calls := 0
		c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
			calls++
			if calls == 1 {
				fmt.Fprint(w, `{"code":0,"data":[{"id":"a"}],"total_datasets":2}`)
				return
			}
			fmt.Fprint(w, body)
		})
		if result, err := c.ExecuteUserCommand(NewCommand("api_list_datasets")); err == nil || result != nil || calls != 2 {
			t.Fatal("published an incomplete catalog or retried", body, err, calls)
		}
	}
}
