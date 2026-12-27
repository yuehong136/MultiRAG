package cli

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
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
		"SHOW USERS PLAN QUOTA 0;": "admin_show_users_plan_quota", "SHOW USERS PLAN QUOTA 100": "admin_show_users_plan_quota",
		"SHOW USERS PLAN SUMMARY;":                         "admin_show_users_plan_summary",
		"SHOW ROLE 'staff'":                                "admin_show_role",
		"SHOW USER 'a@b.invalid';":                         "admin_show_user",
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
		if err != nil || cmd.Type != "admin_show_current" {
			t.Fatal(text, cmd, err)
		}
	}
	for _, text := range []string{"SHOW ROLE 'staff' trailing;", "SHOW CURRENT; extra;", "SHOW USERS PLAN", "SHOW USERS PLAN SUMMARY trailing;", "SHOW USERS PLAN QUOTA;", "SHOW USERS PLAN QUOTA -1", "SHOW USERS PLAN QUOTA 101", "SHOW USERS PLAN QUOTA 1.5", "SHOW USERS PLAN QUOTA 1 extra", "SHOW USER PERMISSION 'a@b.invalid';", "LIST USERS bad;", "PURGE PREVIEW USER 'a@b.invalid' trailing;", "SHOW USERS SUMMARY; LIST USERS;"} {
		if _, err := NewParser(text).Parse(true); err == nil {
			t.Errorf("accepted %s", text)
		}
	}
}

func TestAdminTaskSummaryGrammar(t *testing.T) {
	for _, q := range []string{"SHOW TASKS SUMMARY", "show tasks summary;"} {
		cmd, err := NewParser(q).Parse(true)
		if err != nil || cmd.Type != "admin_show_tasks_summary" {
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

func TestAdminRoleDefaultModels(t *testing.T) {
	for _, tc := range []struct{ sql, method, body string }{
		{"SHOW ROLE 'staff' DEFAULT MODELS;", "GET", ""},
		{"SET ROLE 'staff' DEFAULT VISION '42';", "PATCH", `{"model_id":42,"model_type":"vision"}`},
		{"SET ROLE 'staff' DEFAULT CHAT 'm@i@p';", "PATCH", `{"model_name":"m@i@p","model_type":"chat"}`},
		{"RESET ROLE 'staff' DEFAULT RERANK;", "DELETE", `{"model_type":"rerank"}`},
	} {
		t.Run(tc.sql, func(t *testing.T) {
			cmd, err := NewParser(tc.sql).Parse(true)
			if err != nil {
				t.Fatal(err)
			}
			if _, err = NewParser(tc.sql).Parse(false); err == nil {
				t.Fatal("accepted user command")
			}
			var calls int
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				data, _ := io.ReadAll(r.Body)
				if r.URL.Path != "/api/v1/admin/roles/staff/default-models" || r.Method != tc.method || string(data) != tc.body || r.Header.Get("Authorization") != "local" {
					t.Error("invalid role request", r.URL.Path, r.Method, string(data))
				}
				w.WriteHeader(501)
			}))
			defer server.Close()
			client := NewMultiRAGClient("admin")
			app := newTestCLIWithClient(t, client)
			u, _ := url.Parse(server.URL)
			client.HTTPClient.Host = u.Hostname()
			client.HTTPClient.Port, _ = strconv.Atoi(u.Port())
			if _, err = app.ExecuteCommand(cmd); err == nil || calls != 0 {
				t.Fatal("missing admin auth accepted")
			}
			client.HTTPClient.LoginToken = "local"
			if _, err = app.ExecuteCommand(cmd); err == nil || calls != 1 {
				t.Fatal("expected enterprise failure", err, calls)
			}
		})
	}
	for _, bad := range []string{"SET DEFAULT CHAT '42';", "RESET DEFAULT CHAT;", "SET ROLE 'staff' DEFAULT CHAT '0';", "SHOW ROLE 'staff' DEFAULT;", "RESET ROLE 'staff' DEFAULT CHAT 'bad';", "STARTUP SERVICE 1;"} {
		if _, err := NewParser(bad).Parse(true); err == nil {
			t.Error("unexpected success", bad)
		}
	}
}

func TestSortedAdminResponses(t *testing.T) {
	for _, stmt := range []string{"SHOW USER 'person@example.invalid' SUMMARY;", "SHOW USERS SUMMARY;", "LIST USERS STORAGE TOP 3;"} {
		t.Run(stmt, func(t *testing.T) {
			list := strings.HasPrefix(stmt, "LIST")
			value := `{"capacity":9007199254740993,"used":0,"additional":7}`
			if list {
				value = `[{"capacity":9007199254740993,"used":0},{"additional":7,"used":2}]`
			}
			client := NewMultiRAGClient("admin")
			client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || r.Header.Get("Authorization") != "admin-session" || !strings.HasPrefix(r.URL.Path, "/api/v1/admin/users") {
					t.Error("incorrect admin request")
				}
				fmt.Fprintf(w, `{"code":0,"data":%s}`, value)
			})
			client.HTTPClient.LoginToken = "admin-session"
			app := newTestCLIWithClient(t, client)
			result, err := registryCommand(t, app, stmt)
			if err != nil || result.TimeCost() <= 0 {
				t.Fatal(err)
			}
			for _, format := range []OutputFormat{OutputFormatPlain, OutputFormatTable, OutputFormatJSON} {
				out := renderUsage(t, result, format)
				if !strings.Contains(out, "9007199254740993") || strings.Contains(out, "_order") || strings.Contains(out, "_columns") {
					t.Fatal(out)
				}
				if format == OutputFormatJSON && !json.Valid([]byte(out)) {
					t.Fatal(out)
				}
				if format != OutputFormatJSON || !list {
					used, capacity, other := strings.Index(out, "used"), strings.Index(out, "capacity"), strings.Index(out, "additional")
					if other < 0 || capacity <= other || used <= capacity {
						t.Fatal(out)
					}
				}
			}
		})
	}
	rows := []map[string]any{{"b": 2, "a": 1}, {"extra": 3}}
	result := &CommonResponse{Data: rows}
	out := renderUsage(t, result, OutputFormatPlain)
	if !strings.Contains(out, "extra") || len(rows[0]) != 2 || len(rows[1]) != 1 || rows[1]["extra"] != 3 {
		t.Fatal("table rendering lost columns or modified source rows")
	}
}

func TestSortedAdminResponseErrorsAndFallback(t *testing.T) {
	for _, list := range []bool{false, true} {
		decode, cmd := decodeAdminObject, NewCommand("admin_show_users_summary_command")
		fallback, bad, notice := `{"used":42}`, `{"_order":[7]}`, `{"error":"not supported"}`
		if list {
			decode, cmd = decodeAdminRows, NewCommand("admin_list_users_condition_command")
			fallback, bad, notice = `[{"used":42}]`, `[{"_columns":["used",7]}]`, `[{"error":"not supported"}]`
		}
		response := func(payload string) *Response {
			return &Response{StatusCode: 200, Body: []byte(`{"code":0,"data":` + payload + `}`)}
		}
		for _, invalid := range []*Response{nil, {StatusCode: 501}, response(notice), response(strings.ReplaceAll(notice, "not supported", "secret")), response(bad), response("null"), response("?"), {StatusCode: 200, Body: []byte(`{"code":1,"message":"secret"}`)}} {
			if _, err := decode(cmd, invalid, nil); err == nil || strings.Contains(err.Error(), "secret") {
				t.Fatal("accepted or exposed failed response", invalid)
			}
		}
		result, err := decode(cmd, response(fallback), nil)
		if err != nil || !strings.Contains(renderUsage(t, result, OutputFormatJSON), "42") {
			t.Fatal(err)
		}
	}
}

func TestAdminSortedSummariesAndQuota(t *testing.T) {
	client := NewMultiRAGClient("admin")
	client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.Header.Get("Authorization") != "admin-session" {
			t.Error("missing session")
		}
		if r.URL.Path == "/api/v1/admin/users/quota/summary" {
			fmt.Fprint(w, `{"code":0,"data":{"storage":[{"Users":9007199254740993,"Plan":"Free","extra":"private"}],"apps":[],"api":[{"Plan":"Free","Tokens":123}]}}`)
			return
		}
		fmt.Fprint(w, `{"code":0,"data":{"a":2,"z":9007199254740993}}`)
	})
	client.HTTPClient.LoginToken = "admin-session"
	app := newTestCLIWithClient(t, client)
	for _, stmt := range []string{"SHOW DATA SUMMARY", "SHOW DATA ORPHAN", "SHOW DATA STORAGE", "SHOW DATA INDEX", "SHOW TASKS SUMMARY", "SHOW USERS PLAN SUMMARY"} {
		r, err := registryCommand(t, app, stmt+";")
		if err != nil {
			t.Fatal(stmt, err)
		}
		out := renderUsage(t, r, OutputFormatPlain)
		if !strings.Contains(out, "9007199254740993") || strings.Contains(out, "_order") || strings.Index(out, "a") < 0 || strings.Index(out, "a") >= strings.Index(out, "z") {
			t.Fatal(stmt, out)
		}
	}
	r, err := registryCommand(t, app, "SHOW QUOTA SUMMARY;")
	if err != nil {
		t.Fatal(err)
	}
	for _, format := range []OutputFormat{OutputFormatPlain, OutputFormatTable, OutputFormatJSON} {
		out := renderUsage(t, r, format)
		if !strings.Contains(out, "9007199254740993") || strings.Contains(out, "private") {
			t.Fatal(out)
		}
		if format == OutputFormatJSON {
			if !json.Valid([]byte(out)) {
				t.Fatal(out)
			}
		} else if !strings.Contains(out, "No data") || !strings.Contains(out, "API Requests") || !strings.Contains(strings.ToLower(out), "plan") || strings.Index(strings.ToLower(out), "plan") >= strings.Index(strings.ToLower(out), "users") {
			t.Fatal(out)
		}
	}
	for _, bad := range []string{`{"api":{}}`, `{"storage":[null]}`, `{"apps":[{"error":"private"}]}`} {
		if _, err := HandleCommonDataResponse(&Response{StatusCode: 200, Body: []byte(`{"code":0,"data":` + bad + `}`)}, "admin_show_quota_summary"); err == nil || strings.Contains(err.Error(), "private") {
			t.Fatal(bad)
		}
	}
}

func TestAdminDependencyCommands(t *testing.T) {
	for _, stmt := range []string{"LIVE;", "health"} {
		client := NewMultiRAGClient("admin")
		client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Method != "GET" || r.Header.Get("Authorization") != "" {
				t.Error("unexpected credentials on health probe")
			}
			switch r.URL.Path {
			case "/live":
				fmt.Fprint(w, `{"code":0}`)
			case "/healthz":
				fmt.Fprint(w, `{"code":0,"data":{"status":"ok","message_queue":"ok"}}`)
			default:
				t.Error("unexpected path", r.URL.Path)
			}
		})
		client.HTTPClient.LoginToken = "fixture"
		app := newTestCLIWithClient(t, client)
		cmd, err := NewParser(stmt).Parse(true)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := app.ExecuteCommand(cmd); err != nil {
			t.Fatal(err)
		}
		if _, err = NewParser(stmt).Parse(false); err == nil {
			t.Fatal("user mode permitted", stmt)
		}
		if _, err = NewParser(stmt + " extra").Parse(true); err == nil {
			t.Fatal("accepted trailing input", stmt)
		}
	}
}

func TestAdminListUsersRejectsDuplicateResponseWithoutUserData(t *testing.T) {
	const reply = `{"code":0,"data":[{"email":"private@example.invalid"}]}`
	for _, action := range []string{"admin_list_users_command", "admin_list_users_condition_command"} {
		resp := &Response{StatusCode: http.StatusOK, Body: []byte(reply + reply)}
		result, err := decodeAdminRows(NewCommand(action), resp, nil)
		if result != nil || err == nil || strings.Contains(err.Error(), "private") || !strings.Contains(err.Error(), fmt.Sprintf("byte %d", len(reply)+1)) {
			t.Fatalf("%s must report the byte offset without response content", action)
		}
		resp.Body = []byte(`{"code":400,"message":"private@example.invalid"}`)
		if _, err := decodeAdminRows(NewCommand(action), resp, nil); err == nil || strings.Contains(err.Error(), "private") {
			t.Fatalf("%s must redact server errors", action)
		}
	}
}

func TestAdminTokenStatsGrammar(t *testing.T) {
	for _, tc := range []struct {
		input, kind string
		params      map[string]any
	}{
		{"STATS USER 'a@b.invalid';", "admin_stats_user", map[string]any{"user_name": "a@b.invalid", "granularity": "HOUR"}},
		{"stats user 'a b' from '2024-01-03' day", "admin_stats_user", map[string]any{"user_name": "a b", "from": "2024-01-03", "granularity": "DAY"}},
		{"STATS USER 'member' TO '2024-02-29 15:23:45' MONTH;", "admin_stats_user", map[string]any{"user_name": "member", "to": "2024-02-29 15:23:45", "granularity": "MONTH"}},
		{"STATS USERS", "admin_stats_users", map[string]any{"top": 10}},
		{"STATS USERS TOP 7 FROM '2024-02-29' TO '2024-02-29';", "admin_stats_users", map[string]any{"top": 7, "from": "2024-02-29", "to": "2024-02-29"}},
		{"STATS SUMMARY;", "admin_stats_summary", map[string]any{}},
		{"STATS SUMMARY FROM '2024-01-01 01:02:03';", "admin_stats_summary", map[string]any{"from": "2024-01-01 01:02:03"}},
	} {
		cmd, err := NewParser(tc.input).Parse(true)
		if err != nil || cmd.Type != tc.kind || len(cmd.Params) != len(tc.params) {
			t.Fatal(tc.input, cmd, err)
		}
		for key, expected := range tc.params {
			if cmd.Params[key] != expected {
				t.Fatal(tc.input, key, cmd.Params)
			}
		}
		if _, err = NewParser(tc.input).Parse(false); err == nil {
			t.Fatal("user mode accepted", tc.input)
		}
	}
	for _, input := range []string{
		"STATS", "STATS MODEL", "STATS USER", "STATS USER '   '", "STATS USER member", "STATS USER 'member' WEEK", "STATS USER 'a' DAY DAY",
		"STATS USERS TOP -1", "STATS USERS TOP 0", "STATS USERS TOP 2.1", "STATS USERS TOP 999999999999999999999", "STATS USERS DAY",
		"STATS SUMMARY TOP 1", "STATS SUMMARY FROM '2025-02-29'", "STATS SUMMARY FROM '2024-01-02' TO '2024-01-01'",
		"STATS SUMMARY TO 'bad'", "STATS USER 'x' FROM '2024-01-01' FROM '2024-01-01'", "STATS SUMMARY;;", "STATS USERS; LIST USERS;",
	} {
		if _, err := NewParser(input).Parse(true); err == nil {
			t.Fatal("accepted invalid statistics syntax", input)
		}
	}
}

func TestAdminTokenStatsHTTP(t *testing.T) {
	web := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("statistics dispatched to web")
		w.WriteHeader(http.StatusForbidden)
	}))
	defer web.Close()
	received := make(chan string, 10)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.Header.Get("Authorization") != "admin-session" || r.ContentLength > 0 {
			t.Error("wrong admin authentication or method")
		}
		received <- r.URL.RequestURI()
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/api/v1/admin/stats/token/summary" {
			fmt.Fprint(w, `{"code":0,"data":{"tokens":9007199254740993}}`)
			return
		}
		fmt.Fprint(w, `{"code":0,"data":[{"tokens":9007199254740993}]}`)
	}))
	defer server.Close()
	configure := func(server *httptest.Server) *HTTPClient {
		addr, _ := url.Parse(server.URL)
		client := NewHTTPClient()
		client.Host = addr.Hostname()
		client.Port, _ = strconv.Atoi(addr.Port())
		return client
	}
	admin := configure(server)
	admin.APIKey = "not-a-session"
	app := &CLI{client: &MultiRAGClient{HTTPClient: configure(web), ServerType: "admin"}, AdminServerClient: admin}
	for _, tc := range []struct{ input, path string }{
		{"STATS USER 'a+b &c@example.invalid' FROM '2024-01-01 00:00:00' MONTH", "?from=2024-01-01+00%3A00%3A00&granularity=MONTH&user_name=a%2Bb+%26c%40example.invalid"},
		{"STATS USERS", "/users?top=10"},
		{"STATS USERS TOP 3 FROM '2024-02-01' TO '2024-02-29'", "/users?from=2024-02-01&to=2024-02-29&top=3"},
		{"STATS SUMMARY", "/summary"},
	} {
		cmd, err := NewParser(tc.input).Parse(true)
		if err != nil {
			t.Fatal(err)
		}
		admin.LoginToken = ""
		if _, err = app.ExecuteAdminCommand(cmd); err == nil {
			t.Fatal("key-only authentication succeeded")
		}
		admin.LoginToken = "admin-session"
		app.client.ServerType = "user"
		if _, err = app.ExecuteAdminCommand(cmd); err == nil {
			t.Fatal("user mode dispatched statistics")
		}
		app.client.ServerType = "admin"
		if len(received) > 0 {
			t.Fatal("sent request without admin login")
		}
		result, err := app.ExecuteAdminCommand(cmd)
		if err != nil || len(received) != 1 {
			t.Fatal("wrong dispatch", err)
		}
		if got := <-received; got != "/api/v1/admin/stats/token"+tc.path {
			t.Fatal(got)
		}
		var tokens any
		if cmd.Type == "admin_stats_summary" {
			tokens = result.(*CommonDataResponse).Data["tokens"]
		} else {
			tokens = result.(*CommonResponse).Data[0]["tokens"]
		}
		if tokens != json.Number("9007199254740993") {
			t.Fatal("lost integer precision", tokens)
		}
	}
}

func TestAdminTokenStatsRejectsPlaceholderAndMalformedData(t *testing.T) {
	for _, action := range []string{"admin_stats_user", "admin_stats_users", "admin_stats_summary", "admin_list_user_operation_logs"} {
		decode := HandleCommonResponse
		placeholder := `[{"error":"private-user is not supported"}]`
		if action == "admin_stats_summary" {
			decode = HandleCommonDataResponse
			placeholder = `{"error":"private-user is not supported"}`
		}
		for _, resp := range []*Response{
			{StatusCode: 501, Body: []byte("private-user")},
			{StatusCode: 200, Body: []byte(`{"code":0,"data":` + placeholder + `}`)},
			{StatusCode: 200, Body: []byte(`{"code":0,"data":null}`)},
			{StatusCode: 200, Body: []byte(`{"code":400,"message":"private-user"}`)},
			{StatusCode: 200, Body: []byte(`{"code":0}{"code":1}`)},
		} {
			if _, err := decode(resp, action); err == nil || strings.Contains(err.Error(), "private-user") {
				t.Fatal("statistics failure not safely reported", action, err)
			}
		}
	}
}

func TestAdminOperationLogs(t *testing.T) {
	for _, bad := range []string{"LIST USER '   ' LOGS", "LIST USER member LOGS", "LIST USER 'u' LOGS 0", "LIST USER 'u' LOGS -1", "LIST USER 'u' LOGS +1", "LIST USER 'u' LOGS 1.5", "LIST USER 'u' LOGS 9223372036854775808", "LIST USER 'u' LOGS 7 8", "LIST USER 'u' LOGS; LIST USERS;", "LIST USER 'u' LOGS;;"} {
		if _, err := NewParser(bad).Parse(true); err == nil {
			t.Fatal("accepted invalid operation logs syntax", bad)
		}
	}
	received := make(chan string, 4)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.Header.Get("Authorization") != "admin-session" || r.ContentLength > 0 {
			t.Error("wrong operation log request")
		}
		received <- r.URL.RequestURI()
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"code":0,"data":[{"operation":"login","duration_ms":9007199254740993}]}`)
	}))
	defer server.Close()
	addr, _ := url.Parse(server.URL)
	admin := NewHTTPClient()
	admin.Host = addr.Hostname()
	admin.Port, _ = strconv.Atoi(addr.Port())
	admin.APIKey = "not-a-session"
	app := &CLI{client: &MultiRAGClient{ServerType: "admin"}, AdminServerClient: admin}
	for _, tc := range []struct {
		input string
		days  int
	}{
		{"LIST USER 'a+b &c@example.invalid' LOGS;", 7},
		{"list user 'a+b &c@example.invalid' logs 30", 30},
	} {
		if _, err := NewParser(tc.input).Parse(false); err == nil {
			t.Fatal("user mode accepted logs")
		}
		cmd, err := NewParser(tc.input).Parse(true)
		if err != nil || cmd.Type != "admin_list_user_operation_logs" || cmd.Params["days"] != tc.days {
			t.Fatal("invalid command or default", cmd, err)
		}
		admin.LoginToken = ""
		if _, err = app.ExecuteAdminCommand(cmd); err == nil {
			t.Fatal("accepted API key")
		}
		admin.LoginToken = "admin-session"
		app.client.ServerType = "user"
		if _, err = app.ExecuteAdminCommand(cmd); err == nil {
			t.Fatal("accepted non-admin")
		}
		if len(received) != 0 {
			t.Fatal("session denial made a request")
		}
		app.client.ServerType = "admin"
		response, err := app.ExecuteAdminCommand(cmd)
		if err != nil || response.(*CommonResponse).Data[0]["duration_ms"] != json.Number("9007199254740993") {
			t.Fatal("bad audit response", response, err)
		}
		if got := <-received; got != fmt.Sprintf("/api/v1/admin/logs?days=%d&user_name=a%%2Bb+%%26c%%40example.invalid", tc.days) {
			t.Fatal("incorrect operation log path", got)
		}
	}
}

func TestAdminListUsersSendsFiltersOnlyInQuery(t *testing.T) {
	for _, tc := range []struct {
		command string
		want    url.Values
	}{
		{"LIST USERS;", url.Values{}},
		{"LIST USERS INACTIVE;", url.Values{"status": {"inactive"}}},
		{"LIST USERS STORAGE TOP 3;", url.Values{"order": {"storage"}, "top": {"3"}}},
		{"LIST USERS ACTIVE STORAGE TOP 3 PLAN 'team & gold' DAYS 7 QUOTA 0;", url.Values{"status": {"active"}, "order": {"storage"}, "top": {"3"}, "plan": {"team & gold"}, "days": {"7"}, "quota": {"0"}}},
	} {
		t.Run(tc.command, func(t *testing.T) {
			client := NewMultiRAGClient("admin")
			client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(r.Body)
				if err != nil || len(body) != 0 || r.Method != "GET" || r.URL.Path != "/api/v1/admin/users" || r.Header.Get("Authorization") != "admin-session" {
					t.Error("expected authorized GET without body")
				}
				q := r.URL.Query()
				for _, k := range []string{"status", "order"} {
					if q.Has(k) {
						q.Set(k, strings.ToLower(q.Get(k)))
					}
				}
				if q.Encode() != tc.want.Encode() {
					t.Errorf("query %q, want %q", q.Encode(), tc.want.Encode())
				}
				fmt.Fprint(w, `{"code":0,"data":[]}`)
			})
			client.HTTPClient.LoginToken = "admin-session"
			if _, err := registryCommand(t, newTestCLIWithClient(t, client), tc.command); err != nil {
				t.Fatal(err)
			}
		})
	}
}
