package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

func TestNamedResourceSyntax(t *testing.T) {
	for _, input := range []string{"CREATE DATASET 'demo'", "DROP DATASET 'demo'", "LIST MEMORIES", "REMOVE INGESTION TASKS 'one two'"} {
		for _, suffix := range []string{"", ";"} {
			if cmd, err := NewParser(input + suffix).Parse(false); err != nil || cmd == nil {
				t.Fatal(input, err)
			}
		}
	}
	for _, old := range []string{"CREATE DATASET 'demo' WITH EMBEDDING 'model' PARSER 'naive';", "CREATE DATASET 'demo' WITH EMBEDDING 'model' PIPELINE 'mapping';"} {
		if cmd, err := NewParser(old).Parse(false); err == nil || cmd != nil {
			t.Fatal("retired syntax accepted", old)
		}
	}
}

func TestDropExactResource(t *testing.T) {
	for _, tc := range []struct{ kind, path, field, list, count string }{
		{"dataset", "datasets", "name", "", "total_datasets"},
		{"agent", "agents", "title", "canvas", "total"},
		{"search", "searches", "name", "search_apps", "total"},
		{"chat", "chats", "name", "chats", "total"},
		{"memory", "memories", "name", "memory_list", "total_count"},
	} {
		t.Run(tc.kind, func(t *testing.T) {
			id := strings.Repeat("a", 32)
			const name = "demo & 试"
			c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer owned" {
					t.Error("missing actor")
				}
				path := "/api/v1/" + tc.path
				if r.Method == "GET" {
					if r.URL.Path != path || r.URL.Query().Get("keywords") != name {
						t.Error("unexpected lookup", r.URL)
					}
					items := []map[string]string{{"id": strings.Repeat("b", 32), tc.field: name + " copy"}, {"id": id, tc.field: name}}
					result := map[string]any{"retcode": 0, "data": map[string]any{tc.list: items, tc.count: len(items)}}
					if tc.kind == "dataset" {
						delete(result, "retcode")
						result["code"] = 0
						result["data"] = items
						result[tc.count] = len(items)
					}
					json.NewEncoder(w).Encode(result)
					return
				}
				if r.Method != "DELETE" {
					t.Error(r.Method)
				}
				if tc.kind == "dataset" {
					var payload map[string][]string
					if r.URL.Path != path || json.NewDecoder(r.Body).Decode(&payload) != nil || len(payload) != 1 || len(payload["ids"]) != 1 || payload["ids"][0] != id {
						t.Error("unsafe selection", payload)
					}
					fmt.Fprint(w, `{"code":0,"data":{"success_count":1}}`)
					return
				}
				if r.URL.Path != path+"/"+id || r.ContentLength != 0 {
					t.Error("unexpected deletion", r.URL, r.ContentLength)
				}
				fmt.Fprint(w, `{"code":0,"data":true}`)
			})
			cmd, err := NewParser("DROP " + tc.kind + " '" + name + "';").Parse(false)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := c.ExecuteUserCommand(cmd)
			if err != nil || resp.Type() != "simple" {
				t.Fatal(err)
			}
		})
	}
}

func TestDropRejectsUnconfirmedAndAmbiguous(t *testing.T) {
	for _, s := range []string{"DROP CHAT '';", "DROP MEMORY ' ';", "DROP DATASET 'one'; other", "DROP AGENT 'one' SESSION 'x';", "LIST MEMORIES; other", "DROP SEARCH 'one' ALL;"} {
		if _, err := NewParser(s).Parse(false); err == nil {
			t.Error(s)
		}
	}
	for _, body := range []string{`{"code":0,"data":false}`, `{"code":0,"data":null}`, `{"code":403,"message":"secret"}`, `{"data":true}`, `{"code":0,"retcode":1,"data":true}`, `{"code":0,"data":{"success_count":0}}`, `{"code":0,"data":{"success_count":1,"errors":["secret"]}}`} {
		for _, command := range []string{"api_drop_dataset", "api_drop_chat"} {
			if result, err := HandleSimpleResponse(&Response{StatusCode: 200, Body: []byte(body)}, command); err == nil || result != nil || strings.Contains(err.Error(), "secret") {
				t.Error(body, err)
			}
		}
	}
	id := strings.Repeat("a", 32)
	row := fmt.Sprintf(`{"id":"%s","name":"demo"}`, id)
	for _, body := range []string{
		`{"code":0,"data":null,"total_datasets":0}`,
		`{"code":0,"data":[],"total_datasets":0}`,
		`{"code":0,"data":[` + row + `],"total_datasets":2}`,
		`{"code":0,"data":[` + row + `]}`,
		`{"code":0,"data":[` + row + `,` + strings.ReplaceAll(row, id, strings.Repeat("b", 32)) + `],"total_datasets":2}`,
		`{"code":0,"data":[{"id":"../unsafe","name":"demo"}],"total_datasets":1}`,
		`{"code":403,"message":"secret"}`,
	} {
		c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Method != "GET" {
				t.Error("unsafe delete", body)
			}
			fmt.Fprint(w, body)
		})
		cmd, err := NewParser("DROP DATASET 'demo';").Parse(false)
		if err != nil {
			t.Fatal(err)
		}
		if result, err := c.ExecuteUserCommand(cmd); err == nil || result != nil || strings.Contains(err.Error(), "secret") {
			t.Fatal(body, err)
		}
	}
}

func TestDropChecksAdditionalPages(t *testing.T) {
	c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" {
			t.Error("ambiguous deletion attempted")
		}
		rows := []map[string]string{}
		switch r.URL.Query().Get("page") {
		case "1":
			for i := 1; i <= 100; i++ {
				rows = append(rows, map[string]string{"id": fmt.Sprintf("%032x", i), "name": fmt.Sprintf("demo%d", i)})
			}
		case "2":
			rows = append(rows, map[string]string{"id": strings.Repeat("a", 32), "name": "demo1"})
		default:
			t.Error("wrong page")
		}
		json.NewEncoder(w).Encode(map[string]any{"code": 0, "data": rows, "total_datasets": 101})
	})
	cmd, err := NewParser("DROP DATASET 'demo1';").Parse(false)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.ExecuteUserCommand(cmd); err == nil || !strings.Contains(err.Error(), "ambiguous") {
		t.Error(err)
	}
}
