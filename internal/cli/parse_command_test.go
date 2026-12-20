package cli

import (
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"testing"
)

func TestParseAndProviderTaskSyntax(t *testing.T) {
	for input, kind := range map[string]string{
		"PARSE WITH 'MinerU2.5@one@GiteeAI' FILE 'document.pdf';":                 "api_model_parse_file",
		"PARSE WITH 'MinerU2.5@one@GiteeAI' URL 'https://files.invalid/doc.pdf';": "api_model_parse_file",
		"PARSE FILE 'document.pdf';":                                              "user_parse_local_file_command",
		"LIST PROVIDER 'GiteeAI' INSTANCE 'one' TASKS;":                           "api_list_provider_instance_tasks",
		"SHOW PROVIDER 'GiteeAI' INSTANCE 'one' TASK 'job-1';":                    "api_show_provider_instance_task",
	} {
		cmd, err := NewParser(input).Parse(false)
		if err != nil || cmd.Type != kind {
			t.Fatalf("%s: %v %v", input, cmd, err)
		}
		if kind == "api_list_provider_instance_tasks" || kind == "api_show_provider_instance_task" {
			if cmd.Params["provider_name"] != "GiteeAI" || cmd.Params["instance_name"] != "one" {
				t.Fatal("task composite not resolved")
			}
		}
	}
	for _, input := range []string{
		"PARSE WITH 'bad' FILE 'a';", "PARSE WITH 'm@@GiteeAI' FILE 'a';", "PARSE FILE 'a' URL 'https://files.invalid/x';",
		"PARSE FILE 'a'; ignored", "PARSE FILE 'a'", "PARSE URL 'file:///secret';",
		"LIST 'one@GiteeAI' TASKS;", "LIST PROVIDER 'GiteeAI' INSTANCE '' TASKS;", "LIST PROVIDER 'GiteeAI' INSTANCE 'one' TASKS SYNC;", "LIST 'one' TASKS;", "LIST '@GiteeAI' TASKS;", "LIST PROVIDER 'GiteeAI' INSTANCE 'one' TASKS; ignored",
		"SHOW 'one@GiteeAI' TASK 'job-1';", "SHOW PROVIDER 'GiteeAI' INSTANCE 'one' TASK '../secret';", "SHOW PROVIDER 'GiteeAI' INSTANCE 'one' TASK 'job-1'; ignored",
	} {
		if cmd, err := NewParser(input).Parse(false); err == nil {
			t.Fatal("accepted invalid syntax", input, cmd)
		}
	}
}

func TestParseTaskEnvelopeStrictness(t *testing.T) {
	for _, body := range []string{`{"data":{"task_id":"job","status":"pending"}}`, `{"code":0,"retcode":1,"data":{"task_id":"job","status":"pending"}}`, `{"code":0,"data":{}}`, `{"code":0,"data":{"task_id":"job","status":"success"}}`} {
		if _, err := parseTaskResponse(&Response{StatusCode: 200, Body: []byte(body)}, "task", false); err == nil {
			t.Fatal("invalid task response accepted", body)
		}
	}
	if _, err := parseTaskResponse(&Response{StatusCode: 200, Body: []byte(`{"retcode":0,"data":{"task_id":"job","status":"pending"}}`)}, "task", false); err != nil {
		t.Fatal(err)
	}
}

func TestParseFileUsesSelectedModel(t *testing.T) {
	calls := 0
	srv := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		if body["model_name"] != "MinerU2.5" || body["provider_name"] != "GiteeAI" || body["instance_name"] != "one" || r.URL.Path != "/api/v1/file/parse" {
			t.Error("selected model lost", body)
		}
		fmt.Fprint(w, `{"code":0,"data":{"task_id":"job","status":"pending"}}`)
	}))
	defer srv.Close()
	u, _ := url.Parse(srv.URL)
	host, port, _ := net.SplitHostPort(u.Host)
	number, _ := strconv.Atoi(port)
	c := NewMultiRAGClient("user")
	c.HTTPClient.Host = host
	c.HTTPClient.Port = number
	c.HTTPClient.LoginToken = "controlled"
	for _, syntax := range []string{"USE MODEL 'MinerU2.5@one@GiteeAI';", "PARSE URL 'https://files.invalid/doc.pdf';"} {
		cmd, err := NewParser(syntax).Parse(false)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := c.ExecuteUserCommand(cmd); err != nil {
			t.Fatal(err)
		}
	}
	c.CurrentModel = &CurrentModel{Model: "MinerU2.5", Instance: "", Provider: "GiteeAI"}
	cmd, _ := NewParser("PARSE URL 'https://files.invalid/doc.pdf';").Parse(false)
	if _, err := c.ExecuteUserCommand(cmd); err == nil || calls != 1 {
		t.Fatal("invalid selected model called provider", err, calls)
	}
}

func TestProviderTaskListAndSelectedKey(t *testing.T) {
	const stmt = "LIST PROVIDER 'GiteeAI' INSTANCE 'team east' TASKS;"
	client := NewMultiRAGClient("user")
	client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.Header.Get("Authorization") != "Bearer test-credential" {
			t.Error("user authentication or method changed")
		}
		switch r.URL.EscapedPath() {
		case "/api/v1/providers/GiteeAI/instances/team%20east/tasks":
			fmt.Fprint(w, `{"code":0,"data":[{"task_id":"job-1","status":"failed","debug":"test-credential"}]}`)
		case "/api/v1/system/version":
			fmt.Fprint(w, `{"code":0,"data":"v1-fixture"}`)
		default:
			t.Error("unexpected path", r.URL.EscapedPath())
		}
	})
	app := newTestCLIWithClient(t, client)
	for input, want := range map[string]string{stmt: "job-1", "SHOW VERSION;": "v1-fixture", "SHOW KEY;": "********", "LIST API SERVER;": "default", "SHOW CURRENT;": "default"} {
		result, err := registryCommand(t, app, input)
		if err != nil {
			t.Fatal(input, err)
		}
		for _, format := range []OutputFormat{OutputFormatJSON, OutputFormatTable, OutputFormatPlain} {
			out := renderUsage(t, result, format)
			if !strings.Contains(out, want) || strings.Contains(out, "test-credential") {
				t.Fatal("missing result or leaked key", input)
			}
		}
	}
	if _, err := registryCommand(t, app, "RESET KEY;"); err != nil {
		t.Fatal(err)
	}
	for _, input := range []string{stmt, "SHOW KEY;", "SHOW TOKEN;", "SHOW VERSION; trailing", "SHOW KEY; trailing"} {
		if _, err := registryCommand(t, app, input); err == nil {
			t.Fatal("accepted", input)
		}
	}
	if _, err := NewParser(stmt).Parse(true); err == nil {
		t.Fatal("admin parser accepted user tasks")
	}
	for _, body := range []string{`{"code":3,"message":"test-credential"}`, `{"code":0,"data":null}`, `{"code":0,"data":[{"task_id":"a","status":"pending"},{"task_id":"a","status":"running"}]}`} {
		if _, err := parseTaskResponse(&Response{StatusCode: 200, Body: []byte(body)}, "tasks", true); err == nil || strings.Contains(err.Error(), "test-credential") {
			t.Fatal("unsafe task error")
		}
	}
}

func TestServerCommandModes(t *testing.T) {
	for input, kinds := range map[string][2]string{
		"LIST API SERVER;":           {"api_list_api_servers", "admin_list_api_servers"},
		"USE API 'default';":         {"api_use_api_server", "admin_use_api_server"},
		"SHOW API SERVER 'default';": {"api_show_api_server", "admin_show_api_server"},
		"SHOW ADMIN SERVER;":         {"api_show_admin_server", "admin_show_admin_server"},
		"SAVE CONFIG AS 'file';":     {"api_save_config_command", "admin_save_config_command"},
		"USE ADMIN;":                 {"api_use_admin_server", "admin_use_admin_server"},
		"SHOW VERSION;":              {"api_show_version", "admin_show_version_command"},
		"SHOW CURRENT;":              {"api_show_current", "admin_show_current"},
	} {
		for index, kind := range kinds {
			cmd, err := NewParser(input).Parse(index == 1)
			if err != nil || cmd.Type != kind {
				t.Fatal(input, cmd, err)
			}
		}
	}
}
