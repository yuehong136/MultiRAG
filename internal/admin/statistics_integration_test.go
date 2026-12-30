//go:build integration

package admin

import (
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"multirag/internal/testsupport"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/cli"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/server"
	"multirag/internal/utility"
)

type adminFixture struct {
	handler        *Handler
	db             *gorm.DB
	reader         *sql.DB
	client         *cli.CLI
	url, userToken string
}

func newAdminFixture(t *testing.T) *adminFixture {
	t.Helper()
	cfg, err := pgx.ParseConfig(os.Getenv("MULTIRAG_GO_TEST_POSTGRES_DSN"))
	if err != nil || cfg.Host != "127.0.0.1" || !strings.HasPrefix(cfg.Database, "multirag_test_") {
		t.Fatal("loopback scratch PostgreSQL required")
	}
	control := stdlib.OpenDB(*cfg)
	t.Cleanup(func() { control.Close() })
	schema := "g_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	j := testsupport.NewCase(t)
	j.Event("reserve-sql-schema", map[string]any{"schema": schema, "database": cfg.Database, "host": cfg.Host, "port": cfg.Port, "users": []string{"admin", "member"}})
	if _, err = control.Exec("CREATE SCHEMA " + schema); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if _, err := control.Exec("DROP SCHEMA " + schema + " CASCADE"); err != nil {
			t.Error(err)
		}
		var absent bool
		if err := control.QueryRow("SELECT NOT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=$1)", schema).Scan(&absent); err != nil || !absent {
			t.Error("scratch schema cleanup failed")
		}
		j.Event("schema-cleanup-readback", map[string]any{"schema": schema, "absent": absent})
	})
	cfg.RuntimeParams["search_path"] = schema
	writer, reader := stdlib.OpenDB(*cfg), stdlib.OpenDB(*cfg)
	t.Cleanup(func() { reader.Close(); writer.Close() })
	db, err := gorm.Open(postgres.New(postgres.Config{Conn: writer}), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("scratch database connection failed")
	}
	if err = db.AutoMigrate(&entity.User{}); err != nil {
		t.Fatal(err)
	}
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = old })
	if err = server.InitVariables(t.Context(), tasksTestSecretStore{}); err != nil {
		t.Fatal(err)
	}
	tokens := map[string]string{}
	for _, id := range []string{"admin", "member"} {
		admin := id == "admin"
		active := "1"
		u := entity.User{ID: id, Email: id + "@example.invalid", Nickname: id, Status: &active, IsSuperuser: &admin, IsActive: true, IsAuthenticated: true}
		if err = db.Create(&u).Error; err != nil {
			t.Fatal(err)
		}
		tokens[id], err = utility.SignUserJWT(u.ID, server.GetSecretKey())
		if err != nil {
			t.Fatal(err)
		}
	}
	app := gin.New()
	h := NewHandler(NewService())
	NewRouter(h).Setup(app)
	httpServer := testsupport.NewHTTP(t, app)
	addr, _ := url.Parse(httpServer.URL)
	port, _ := strconv.Atoi(addr.Port())
	client, err := cli.NewCLIWithArgs(&cli.ConnectionArgs{AdminMode: true, Host: addr.Hostname(), Port: port})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Cleanup)
	client.AdminServerClient.LoginToken = tokens["admin"]
	t.Logf("database=%s schema=%s", cfg.Database, schema)
	return &adminFixture{handler: h, db: db, reader: reader, client: client, url: httpServer.URL + "/api/v1/admin", userToken: tokens["member"]}
}

func (f *adminFixture) command(t *testing.T, text string) (cli.ResponseIf, error) {
	t.Helper()
	cmd, err := cli.NewParser(text).Parse(true)
	if err != nil {
		t.Fatalf("parse %q: %v", text, err)
	}
	return f.client.ExecuteCommand(cmd)
}
func (f *adminFixture) request(t *testing.T, method, path, body, token string, status int) map[string]any {
	t.Helper()
	req, err := http.NewRequest(method, f.url+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	if token != "" {
		req.Header.Set("Authorization", token)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	var result map[string]any
	if err = json.Unmarshal(data, &result); err != nil || resp.StatusCode != status {
		t.Fatalf("%s %s: %d %s", method, path, resp.StatusCode, data)
	}
	code, ok := result["code"].(float64)
	if !ok || (code == 0) != (status == 200) {
		t.Fatalf("business code %s %v", path, code)
	}
	return result
}
func TestAdminStatisticsIntegration(t *testing.T) {
	f := newAdminFixture(t)
	token := f.client.AdminServerClient.LoginToken
	uid := "member@example.invalid"
	snapshot := func() string {
		var s string
		if err := f.reader.QueryRow("SELECT json_agg(u ORDER BY id)::text FROM t_ai_users u").Scan(&s); err != nil {
			t.Fatal(err)
		}
		return s
	}
	before := snapshot()
	f.request(t, "GET", "/users/plan?quota=90", "", "", 401)
	f.request(t, "GET", "/users/plan?quota=90", "", f.userToken, 403)
	for _, q := range []string{"-1", "invalid", "101", "2&quota=3", ""} {
		f.request(t, "GET", "/users/plan?quota="+q, "", token, 400)
	}
	for _, q := range []string{"0", "100"} {
		f.request(t, "GET", "/users/plan?quota="+q, "", token, 501)
		if _, err := f.command(t, "SHOW USERS PLAN QUOTA "+q+";"); err == nil || !strings.Contains(err.Error(), "not supported") {
			t.Fatal("quota command", err)
		}
	}
	f.request(t, "GET", "/users/plan/summary", "", "", 401)
	f.request(t, "GET", "/users/plan/summary", "", f.userToken, 403)
	f.request(t, "GET", "/users/plan/summary", "", token, 501)
	if _, err := f.command(t, "SHOW USERS PLAN SUMMARY;"); err == nil || !strings.Contains(err.Error(), "not supported") {
		t.Fatal("plan summary dispatch", err)
	}
	resp, err := f.command(t, "LIST USERS;")
	if err != nil || len(resp.(*cli.CommonResponse).Data) != 2 {
		t.Fatal(resp, err)
	}
	resp, err = f.command(t, "SHOW USER 'member@example.invalid';")
	if err != nil || resp.(*cli.CommonDataResponse).Data["email"] != uid {
		t.Fatal(resp, err)
	}
	for i, email := range []string{"admin@example.invalid", uid} {
		obj := f.request(t, "GET", fmt.Sprintf("/users?page=%d&page_size=1", i), "", token, 200)
		rows := obj["data"].([]any)
		if len(rows) != 1 || rows[0].(map[string]any)["email"] != email {
			t.Fatal(obj)
		}
	}
	f.request(t, "GET", "/users?page=x", "", token, 400)
	f.request(t, "GET", "/users", "{", token, 400)
	for _, command := range []string{
		"SHOW USER 'member@example.invalid' ACTIVITY DAYS 2", "SHOW USER 'member@example.invalid' DATASET 'kb' TREE", "SHOW USER 'member@example.invalid' SUMMARY", "SHOW USER 'member@example.invalid' STORAGE", "SHOW USER 'member@example.invalid' INDEX", "SHOW USER 'member@example.invalid' QUOTA", "SHOW USER 'member@example.invalid' PERMISSION",
		"SHOW USERS SUMMARY", "SHOW USERS ACTIVITY DAYS 3 WINDOW 2", "LIST USERS STORAGE TOP 3", "SHOW QUOTA SUMMARY", "SHOW DATA SUMMARY", "SHOW DATA ORPHAN", "SHOW DATA STORAGE", "SHOW DATA INDEX", "PURGE ORPHAN", "PURGE USER 'member@example.invalid'", "PURGE PREVIEW USERS INACTIVE",
	} {
		_, err = f.command(t, command)
		if err == nil || !strings.Contains(err.Error(), "not supported") {
			t.Fatalf("%s: %v", command, err)
		}
	}
	for _, command := range []string{"LIST ROLES;", "SHOW ROLE 'staff';", "CREATE ROLE 'staff';", "ALTER ROLE 'staff' SET DESCRIPTION 'x';", "DROP ROLE 'staff';", "GRANT 'read' ON 'docs' TO ROLE 'staff';", "REVOKE 'read' ON 'docs' FROM ROLE 'staff';"} {
		_, err = f.command(t, command)
		if err == nil || !strings.Contains(err.Error(), "not supported") {
			t.Fatalf("%s: %v", command, err)
		}
	}
	if _, err := cli.NewParser("ALTER USER 'member@example.invalid' SET ROLE staff;").Parse(true); err == nil {
		t.Fatal("retired role assignment accepted")
	}
	f.request(t, "GET", "/roles/staff/permission", "", token, 200)
	for _, route := range []struct{ path, body string }{{"reports", "{}"}, {"storage", ""}, {"index", ""}, {"documents", ""}, {"quota", "{}"}} {
		result := f.request(t, "GET", "/users/"+route.path+"?page=2&page_size=3&top=4", route.body, token, 200)
		data := result["data"].(map[string]any)
		if data["page_index"] != 2.0 || data["page_size"] != 3.0 || !strings.Contains(fmt.Sprint(data["error"]), "not supported") {
			t.Fatal(result)
		}
	}
	f.request(t, "GET", "/users/"+url.PathEscape(common.EncodeToBase64(uid))+"/activity", `{"email":"admin@example.invalid"}`, token, 400)
	f.request(t, "GET", "/users/"+common.EncodeToBase64("missing@example.invalid")+"/summary", "", token, 404)
	f.request(t, "PUT", "/users/"+url.PathEscape(common.EncodeToBase64(uid))+"/role", `{"role_name":"staff"}`, f.userToken, 403)
	f.request(t, "DELETE", "/users/"+url.PathEscape(common.EncodeToBase64(uid))+"/data", "{}", "", 401)
	if before != snapshot() {
		t.Fatal("role, permission or purge requests changed committed users")
	}
	t.Log("user list/detail and pages read back; enterprise statistics, role operations and purges left users unchanged")
}

func TestAdminIngestionSummaryIntegration(t *testing.T) {
	f := newAdminFixture(t)
	for _, test := range []struct {
		token  string
		status int
	}{{"", 401}, {f.userToken, 403}, {f.client.AdminServerClient.LoginToken, 200}} {
		result := f.request(t, "GET", "/ingestion/tasks/summary", "", test.token, test.status)
		if test.status == 200 {
			data := result["data"].(map[string]any)
			if data["command"] != "show_ingestion_tasks_summary" || !strings.Contains(fmt.Sprint(data["error"]), "not supported") || len(data) != 2 {
				t.Fatal(result)
			}
		}
	}
	_, err := f.command(t, "SHOW TASKS SUMMARY;")
	if err == nil || !strings.Contains(err.Error(), "Show ingestion tasks summary") {
		t.Fatal("task summary dispatch", err)
	}
	_, err = f.command(t, "SHOW QUOTA SUMMARY;")
	if err == nil || !strings.Contains(err.Error(), "quota summary") {
		t.Fatal("quota summary dispatch", err)
	}
	t.Log("open-source summary returned the task-specific enterprise notice and no counts")
}

func TestEnterpriseRoutesDoNotEchoCredentials(t *testing.T) {
	f := newAdminFixture(t)
	for _, route := range []struct{ verb, path string }{
		{"GET", "/roles/permission"},
		{"GET", "/sensitive-words"},
		{"POST", "/sensitive-words"},
		{"POST", "/email/verification"},
		{"GET", "/email/verification"},
		{"GET", "/white-list"},
		{"POST", "/white-list"},
		{"POST", "/white-list/batch"},
		{"PUT", "/white-list/1"},
		{"DELETE", "/white-list/1"},
		{"DELETE", "/white-list/batch"},
	} {
		for _, tc := range []struct {
			token  string
			status int
		}{{"", 401}, {f.userToken, 403}, {f.client.AdminServerClient.LoginToken, 501}} {
			data := f.request(t, route.verb, route.path, `{"password":"private-test-value"}`, tc.token, tc.status)
			if strings.Contains(fmt.Sprint(data), "private-test-value") || data["data"] != nil {
				t.Fatal("unexpected response", route, data)
			}
		}
	}
}

func TestAdminUsersAndVersion(t *testing.T) {
	f := newAdminFixture(t)
	token := f.client.AdminServerClient.LoginToken
	for _, path := range []string{"/users", "/version"} {
		f.request(t, "GET", path, "", "", 401)
		f.request(t, "GET", path, "", f.userToken, 403)
	}
	if err := f.db.Model(&entity.User{}).Where("id = ?", "member").Updates(map[string]any{"is_active": false, "nickname": "SECOND_%!"}).Error; err != nil {
		t.Fatal(err)
	}
	resp, err := f.command(t, "SHOW VERSION;")
	if err != nil || resp.(*cli.CommonDataResponse).Data["version_type"] != "open source" || resp.(*cli.CommonDataResponse).Data["version"] != common.GetMultiRAGVersion() {
		t.Fatal(resp, err)
	}
	for _, query := range []string{"page=-1", "page_size=0", "page=1&page=1", "page=9223372036854775807&page_size=10", "quota=101", "quota=-1", "quota=", "quota=0&quota=0", "days=bad", "top=", "order=email%20desc", "sort=unknown", "status=other"} {
		f.request(t, "GET", "/users?"+query, "", token, 400)
	}
	for _, query := range []string{"role=staff", "plan=pro", "top=10", "quota=0", "quota=100", "days=1", "order=documents"} {
		f.request(t, "GET", "/users?"+query, "", token, 501)
	}
	for query, want := range map[string]string{
		"keyword=SECOND":                          "member",
		"keyword=_":                               "member",
		"keyword=%25%21":                          "member",
		"keyword=ADMIN%40EXAMPLE&status=active":   "admin",
		"status=inactive":                         "member",
		"sort=descending&order=email&page_size=1": "member",
		"sort=asc&order=email&page=1&page_size=1": "member",
		"status=active&keyword=member":            "",
	} {
		body := f.request(t, "GET", "/users?"+query, "", token, 200)
		rows := body["data"].([]any)
		if want == "" {
			if len(rows) != 0 {
				t.Fatal(query, rows)
			}
			continue
		}
		if len(rows) != 1 || rows[0].(map[string]any)["email"] != want+"@example.invalid" {
			t.Fatal(query, rows)
		}
		if len(rows[0].(map[string]any)) != 5 {
			t.Fatal("unexpected user fields")
		}
	}
	resp, err = f.command(t, "LIST USERS INACTIVE;")
	if err != nil || len(resp.(*cli.CommonResponse).Data) != 1 || resp.(*cli.CommonResponse).Data[0]["email"] != "member@example.invalid" {
		t.Fatal(resp, err)
	}
	var inactive bool
	if err := f.reader.QueryRow("SELECT NOT is_active FROM t_ai_users WHERE id=$1", "member").Scan(&inactive); err != nil || !inactive {
		t.Fatal("user filters changed membership", err)
	}
}

func TestAdminPasswordResetAccountKinds(t *testing.T) {
	t.Chdir("../..")
	f := newAdminFixture(t)
	token := f.client.AdminServerClient.LoginToken
	body := fmt.Sprintf(`{"new_password":%q}`, encryptedRegistrationPassword(t))
	type saved struct {
		password sql.NullString
		marker   sql.NullString
		kind     string
	}
	read := func(id string) saved {
		t.Helper()
		var row saved
		if err := f.reader.QueryRow("SELECT password, access_token, account_kind FROM t_ai_users WHERE id=$1", id).Scan(&row.password, &row.marker, &row.kind); err != nil {
			t.Fatal(err)
		}
		return row
	}
	for _, kind := range []string{"local", "hybrid", "external"} {
		user := entity.User{ID: kind, Email: kind + "@example.invalid", Nickname: kind, AccountKind: kind}
		if err := f.db.Create(&user).Error; err != nil {
			t.Fatal(err)
		}
		path := "/users/" + url.PathEscape(common.EncodeToBase64(user.Email)) + "/password"
		before := read(kind)
		f.request(t, "PUT", path, body, "", 401)
		f.request(t, "PUT", path, body, f.userToken, 403)
		if before != read(kind) {
			t.Fatal("denied reset changed account")
		}
		if kind == "external" {
			f.request(t, "PUT", path, body, token, 409)
			if before != read(kind) {
				t.Fatal("external account was modified")
			}
			continue
		}
		f.request(t, "PUT", path, body, token, 200)
		after := read(kind)
		if !common.VerifyPassword("owned-password!", after.password.String) || !strings.HasPrefix(after.marker.String, "INVALID_") || after.kind != kind {
			t.Fatalf("incorrect reset for %s", kind)
		}
		f.request(t, "PUT", path, body, token, 200)
		if read(kind) != after {
			t.Fatal("same password must be a no-op")
		}
	}
}

func TestAdminTokenStatsIntegration(t *testing.T) {
	f := newAdminFixture(t)
	admin := f.client.AdminServerClient.LoginToken
	snapshot := func() string {
		var value string
		if err := f.reader.QueryRow("SELECT json_agg(u ORDER BY id)::text FROM t_ai_users u").Scan(&value); err != nil {
			t.Fatal(err)
		}
		return value
	}
	before := snapshot()
	for _, suffix := range []string{"?user_name=private%2Bname%40example.invalid", "?user_name=private&granularity=MoNtH&from=2024-02-29&to=2024-02-29", "/users?top=10", "/summary", "/summary?from=2024-02-29+01%3A02%3A03&to=2024-02-29"} {
		path := "/stats/token" + suffix
		f.request(t, "GET", path, "", "", 401)
		f.request(t, "GET", path, "", f.userToken, 403)
		result := f.request(t, "GET", path, "", admin, 501)
		if result["code"] != float64(common.CodeNotImplemented) || result["data"] != nil || strings.Contains(fmt.Sprint(result), "private") || !strings.Contains(fmt.Sprint(result), "not supported") {
			t.Fatal("unexpected placeholder", result)
		}
	}
	for _, suffix := range []string{"", "?user_name=+", "?user_name=a&user_name=b", "?user_name=a&granularity=minute", "?user_name=a&granularity=day&granularity=hour", "/users", "/users?top=-1", "/users?top=0", "/users?top=1.5", "/users?top=2&top=3", "/users?top=99999999999999999999", "/summary?user_name=x", "/summary?to=", "/summary?from=2025-02-29", "/summary?from=2024-03-01&to=2024-02-01", "/summary?from=2024-01-01&from=2024-01-01"} {
		f.request(t, "GET", "/stats/token"+suffix, "", admin, 400)
	}
	for _, input := range []string{"STATS USER 'private+user@example.invalid' DAY;", "STATS USERS TOP 7;", "STATS SUMMARY;"} {
		if _, err := f.command(t, input); err == nil || !strings.Contains(err.Error(), "not supported") || strings.Contains(err.Error(), "private") {
			t.Fatalf("unexpected CLI result: %v", err)
		}
	}
	if snapshot() != before {
		t.Fatal("statistics changed administrator data")
	}
}

func TestAdminOperationLogsIntegration(t *testing.T) {
	f := newAdminFixture(t)
	admin := f.client.AdminServerClient.LoginToken
	for _, path := range []string{"/logs?user_name=private%2Bname%40example.invalid", "/logs?user_name=private&days=30"} {
		f.request(t, "GET", path, "", "", 401)
		f.request(t, "GET", path, "", f.userToken, 403)
		result := f.request(t, "GET", path, "", admin, 501)
		if result["code"] != float64(common.CodeNotImplemented) || result["data"] != nil || strings.Contains(fmt.Sprint(result), "private") || !strings.Contains(fmt.Sprint(result), "not supported") {
			t.Fatal("misleading operation log result", result)
		}
	}
	for _, query := range []string{"", "days=1", "user_name=+", "user_name=a&user_name=b", "user_name=a&days=", "user_name=a&days=0", "user_name=a&days=+2", "user_name=a&days=%2B2", "user_name=a&days=-2", "user_name=a&days=2.5", "user_name=a&days=1&days=2", "user_name=a&days=9223372036854775808", "user_name=a&scope=all"} {
		f.request(t, "GET", "/logs?"+query, "", admin, 400)
	}
	for _, input := range []string{"LIST USER 'private+name@example.invalid' LOGS;", "LIST USER 'private+name@example.invalid' LOGS 30;"} {
		if _, err := f.command(t, input); err == nil || !strings.Contains(err.Error(), "not supported") || strings.Contains(err.Error(), "private") {
			t.Fatal("unexpected operation log result", err)
		}
	}
}
