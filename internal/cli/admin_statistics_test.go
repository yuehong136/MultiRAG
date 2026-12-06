package cli

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"testing"
	"time"
)

func newTestCLIWithClient(t *testing.T, client *MultiRAGClient) *CLI {
	t.Helper()
	app := &CLI{client: client}
	if err := app.initServers(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(app.Cleanup)
	return app
}

func TestAdminStatisticsGrammar(t *testing.T) {
	for text, kind := range map[string]string{
		"SHOW ROLE 'staff'":                                "admin_show_role",
		"SHOW USER 'a@b.invalid';":                         "admin_show_user_info_command",
		"SHOW USER 'a@b.invalid' DATASET 'kb' TREE;":       "admin_show_user_dataset_command",
		"SHOW USER 'a@b.invalid' PERMISSION;":              "admin_show_user_permission_command",
		"SHOW USERS ACTIVITY DAYS 4 WINDOW 2;":             "admin_show_users_activity_command",
		"LIST USERS;":                                      "admin_list_users_command",
		"LIST USERS STORAGE TOP 3;":                        "admin_list_users_condition_command",
		"PURGE PREVIEW USERS INACTIVE PLAN 'test' DAYS 4;": "admin_purge_users_command",
	} {
		cmd, err := NewParser(text).Parse(true)
		if err != nil || cmd.Type != kind {
			t.Errorf("%s: %v %v", text, cmd, err)
		}
		if _, err = NewParser(text).Parse(false); err == nil {
			t.Errorf("user mode accepted %s", text)
		}
	}
	for _, text := range []string{"SHOW CURRENT", "SHOW CURRENT;"} {
		cmd, err := NewParser(text).Parse(true)
		if err != nil || cmd.Type != "show_current" {
			t.Fatal(text, cmd, err)
		}
	}
	for _, text := range []string{"SHOW ROLE 'staff' trailing;", "SHOW CURRENT; extra;", "SHOW USER PERMISSION 'a@b.invalid';", "LIST USERS bad;", "PURGE PREVIEW USER 'a@b.invalid' trailing;", "SHOW USERS SUMMARY; LIST USERS;"} {
		if _, err := NewParser(text).Parse(true); err == nil {
			t.Errorf("accepted %s", text)
		}
	}
}

func TestAdminTaskSummaryGrammar(t *testing.T) {
	for _, q := range []string{"SHOW TASKS SUMMARY", "show tasks summary;"} {
		cmd, err := NewParser(q).Parse(true)
		if err != nil || cmd.Type != "admin_show_tasks_summary_command" {
			t.Fatal(q, cmd, err)
		}
		if _, err = NewParser(q).Parse(false); err == nil {
			t.Fatal("user mode accepted " + q)
		}
	}
	for _, q := range []string{"SHOW TASKS", "SHOW TASKS SUMMARY extra;"} {
		if _, err := NewParser(q).Parse(true); err == nil {
			t.Fatal(q)
		}
	}
}

func TestAdminIngestionCommandsGrammar(t *testing.T) {
	for _, verb := range []string{"LIST", "STOP", "REMOVE"} {
		text := verb + " USER 'member@example.invalid' INGESTION TASKS 'running';"
		cmd, err := NewParser(text).Parse(true)
		if err != nil || cmd.Params["status"] != "running" || cmd.Params["user_name"] != "member@example.invalid" {
			t.Fatal(text, cmd, err)
		}
		if _, err = NewParser(text).Parse(false); err == nil {
			t.Fatal("user mode accepted", text)
		}
	}
	for _, input := range []string{"STOP INGESTION TASKS '  ';", "REMOVE INGESTION TASKS;", "LIST INGESTION TASKS 'invalid';", "STOP USER 'a' INGESTION TASKS 'running' typo;", "REMOVE USER 'a' INGESTION TASKS 'running';list users;"} {
		if _, err := NewParser(input).Parse(true); err == nil {
			t.Fatal("unexpected acceptance", input)
		}
	}
}

func TestAdminResponseDuration(t *testing.T) {
	const delay = 25 * time.Millisecond
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "fixture-session" {
			t.Error("admin header missing")
		}
		time.Sleep(delay)
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/api/v1/admin/ingestion/tasks/summary" || r.URL.Path == "/api/v1/admin/version" {
			fmt.Fprint(w, `{"code":0,"data":{"total":7}}`)
			return
		}
		fmt.Fprint(w, `{"code":0,"data":[]}`)
	}))
	defer server.Close()
	addr, _ := url.Parse(server.URL)
	port, _ := strconv.Atoi(addr.Port())
	app, err := NewCLIWithArgs(&ConnectionArgs{AdminMode: true, Host: addr.Hostname(), Port: port})
	if err != nil {
		t.Fatal(err)
	}
	defer app.Cleanup()
	app.AdminServerClient.LoginToken = "fixture-session"
	for _, stmt := range []string{"LIST USERS", "SHOW VERSION", "SHOW TASKS SUMMARY", "LIST INGESTION TASKS", "STOP INGESTION TASKS 'fixture'", "REMOVE INGESTION TASKS 'fixture'"} {
		cmd, err := NewParser(stmt).Parse(true)
		if err != nil {
			t.Fatal(err)
		}
		result, err := app.ExecuteCommand(cmd)
		if err != nil {
			t.Fatal(err)
		}
		if result.TimeCost() < delay.Seconds() {
			t.Fatalf("%s: duration %.6fs", stmt, result.TimeCost())
		}
		t.Logf("%s elapsed %.4f s", stmt, result.TimeCost())
	}
}
