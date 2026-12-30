package handler_test

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/router"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

// A disposable PostgreSQL instance uses a random loopback port. Accept it
// only if the independent execution fixture names exactly the same endpoint.
func agentSessionsLocalPostgres(endpoint string) bool {
	if endpoint == "127.0.0.1:5432" {
		return true
	}
	raw, err := os.ReadFile(os.Getenv("MULTIRAG_AGENT_EXECUTION_CONFIG"))
	if err != nil {
		return false
	}
	var cfg struct {
		PostgreSQL struct {
			Host string
			Port int
		}
	}
	if json.Unmarshal(raw, &cfg) != nil || cfg.PostgreSQL.Host != "127.0.0.1" || cfg.PostgreSQL.Port < 1 || cfg.PostgreSQL.Port > 65535 {
		return false
	}
	return endpoint == net.JoinHostPort(cfg.PostgreSQL.Host, strconv.Itoa(cfg.PostgreSQL.Port))
}

// TestAgentSessionsScratchPostgres exercises real JWT/API auth, HTTP and PostgreSQL.
func TestAgentSessionsScratchPostgres(t *testing.T) {
	path := os.Getenv("MULTIRAG_AGENT_SESSIONS_CONFIG")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("private agent sessions config required")
		}
		t.Skip("requires owned scratch PostgreSQL")
	}
	journal := testsupport.NewCase(t)
	var cfg struct {
		AdminDSN   string `json:"admin_dsn"`
		PGEndpoint string `json:"pg_endpoint"`
		Listen     string `json:"listen"`
	}
	raw, err := os.ReadFile(path)
	if err != nil || json.Unmarshal(raw, &cfg) != nil {
		t.Fatal("private config unavailable")
	}
	u, err := url.Parse(cfg.AdminDSN)
	if err != nil || !agentSessionsLocalPostgres(u.Host) || cfg.PGEndpoint != u.Host || !strings.HasPrefix(cfg.Listen, "127.0.0.1:") || strings.HasSuffix(cfg.Listen, ":0") {
		t.Fatal("explicit local endpoints required")
	}
	if err = server.Init(path); err != nil {
		t.Fatal("private server config unavailable")
	}
	if err = server.InitVariables(t.Context(), nil); err != nil {
		t.Fatal("fixture signing key unavailable")
	}
	beforeAdmin := local.GetAdminStatus()
	local.SetAdminStatus(0, "agent session acceptance")
	t.Cleanup(func() { local.SetAdminStatus(beforeAdmin.Status, beforeAdmin.Reason) })
	admin, err := sql.Open("pgx", cfg.AdminDSN)
	if err != nil {
		t.Fatal("admin connection")
	}
	t.Cleanup(func() { admin.Close() })
	name := "multirag_after5e_a_" + strings.ReplaceAll(uuid.NewString(), "-", "")[:16]
	tables := []string{
		"t_ai_users",
		"t_ai_tenants",
		"t_ai_user_tenants",
		"t_ai_user_canvases",
		"t_ai_user_canvas_version",
		entity.APIToken{}.TableName(),
		"t_ai_api4conversations",
	}
	journal.Event("reserve-database", map[string]any{"endpoint": u.Host, "database": name, "config_file": path, "tables": tables})
	var present bool
	if err = admin.QueryRow("SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname=$1)", name).Scan(&present); err != nil || present {
		t.Fatal("database absence precondition", err)
	}
	t.Cleanup(func() {
		_, dropErr := admin.Exec(`DROP DATABASE IF EXISTS "` + name + `" WITH (FORCE)`)
		readErr := admin.QueryRow("SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname=$1)", name).Scan(&present)
		journal.Event("cleanup-database", map[string]any{"endpoint": cfg.PGEndpoint, "database": name, "absent": !present, "drop_ok": dropErr == nil, "read_ok": readErr == nil})
		if dropErr != nil || readErr != nil || present {
			t.Error("database cleanup failed")
		}
	})
	if _, err = admin.Exec(`CREATE DATABASE "` + name + `"`); err != nil {
		t.Fatal("scratch create failed")
	}
	u.Path = "/" + name
	db, err := gorm.Open(postgres.Open(u.String()), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("scratch connect failed")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	reader, err := sql.Open("pgx", u.String())
	if err != nil {
		t.Fatal("independent reader failed")
	}
	t.Cleanup(func() { reader.Close() })
	oldDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = oldDB })
	journal.Event("reserve-schema", map[string]any{"database": name, "schema": "public", "tables": tables})
	if err = db.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.UserCanvas{}, &entity.UserCanvasVersion{}, &entity.APIToken{}, &entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	// Match the production SQLAlchemy DateTime(timezone=False) session columns.
	if err = db.Exec("ALTER TABLE t_ai_api4conversations ALTER COLUMN create_date TYPE timestamp without time zone USING create_date::timestamp without time zone, ALTER COLUMN update_date TYPE timestamp without time zone USING update_date::timestamp without time zone").Error; err != nil {
		t.Fatal(err)
	}
	principals := []string{"owner", "member", "admin", "invited", "revoked", "foreign", "disabled"}
	sessions := []string{"s-a", "s-b", "s-chat", "s-other", "s-private", "s-disabled"}
	journal.Event("reserve-rows", map[string]any{"database": name, "principals": principals, "canvases": []string{"shared", "private", "other", "disabled"}, "sessions": sessions, "api_tokens": []string{"owner-key", "foreign-key"}})
	active, inactive, access := "1", "0", "fixture-present-access"
	for _, id := range principals {
		if err = db.Create(&entity.User{ID: id, Nickname: id, Email: id + "@sessions.invalid", AccessToken: &access}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err = db.Model(&entity.User{}).Where("id = ?", "disabled").Update("is_active", false).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"owner", "foreign", "disabled"} {
		if err = db.Create(&entity.Tenant{ID: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, row := range []struct {
		id, role string
		status   *string
	}{{"member", "normal", &active}, {"admin", "admin", &active}, {"invited", "invite", &active}, {"revoked", "normal", &inactive}} {
		if err = db.Create(&entity.UserTenant{ID: row.id, UserID: row.id, TenantID: "owner", Role: row.role, Status: row.status}).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, canvas := range []entity.UserCanvas{{ID: "shared", UserID: "owner", Permission: "team"}, {ID: "private", UserID: "owner", Permission: "me"}, {ID: "other", UserID: "foreign", Permission: "me"}, {ID: "disabled", UserID: "disabled", Permission: "team"}} {
		if err = db.Create(&canvas).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, id := range []string{"owner", "foreign"} {
		if err = db.Create(&entity.APIToken{TenantID: id, Token: id + "-key"}).Error; err != nil {
			t.Fatal(err)
		}
	}
	stamp := time.Date(2026, 10, 29, 12, 0, 0, 0, time.Local)
	millis := stamp.UnixMilli()
	source, chat, exp := "agent", "chat", "member"
	for _, id := range sessions {
		agentID, userID, kind := "shared", "owner", &source
		switch id {
		case "s-a":
			userID = "foreign"
		case "s-b":
			userID = "member"
		case "s-chat":
			kind = &chat
		case "s-other":
			agentID = "other"
			userID = "foreign"
		case "s-private":
			agentID = "private"
		case "s-disabled":
			agentID = "disabled"
		}
		row := entity.API4Conversation{ID: id, DialogID: agentID, UserID: userID, Name: &id, ExpUserID: &exp, Source: kind, Message: json.RawMessage(`[{"role":"assistant","prompt":"private-start"},{"role":"user"},{"role":"assistant","content":"hello needle","feedback":"feedback-only","attachment":"attachment-only","prompt":"private-prompt","model_id":9007199254740993}]`), Reference: json.RawMessage(`[{"chunks":[null,"legacy-id",false,0,{"chunk_id":"c","doc_type":"image"}]}]`), Tokens: 9007199254740993, DSL: entity.JSONMap{}, BaseModel: entity.BaseModel{CreateDate: &stamp, UpdateDate: &stamp, CreateTime: &millis, UpdateTime: &millis}}
		if err = db.Create(&row).Error; err != nil {
			t.Fatal(err)
		}
		if _, err = reader.Exec("UPDATE t_ai_api4conversations SET dsl=$1::jsonb WHERE id=$2", `{"model_id":9007199254740993}`, id); err != nil {
			t.Fatal(err)
		}
	}
	snapshot := func() string {
		t.Helper()
		var value string
		if err := reader.QueryRow("SELECT COALESCE(json_agg(s ORDER BY id)::text,'[]') FROM t_ai_api4conversations s").Scan(&value); err != nil {
			t.Fatal(err)
		}
		return value
	}
	before := snapshot()
	gin.SetMode(gin.TestMode)
	routes := gin.New()
	router.NewRouter(handler.NewAuthHandler(), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil).Setup(routes)
	journal.Event("reserve-listener", map[string]any{"network": "tcp4", "address": cfg.Listen, "pid": os.Getpid()})
	listener, err := net.Listen("tcp4", cfg.Listen)
	if err != nil {
		t.Fatal(err)
	}
	httpServer := &http.Server{Handler: routes, ReadHeaderTimeout: time.Second}
	done := make(chan error, 1)
	go func() { done <- httpServer.Serve(listener) }()
	t.Cleanup(func() {
		httpServer.Close()
		if err := <-done; !errors.Is(err, http.ErrServerClosed) {
			t.Error(err)
		}
		probe, e := net.DialTimeout("tcp4", cfg.Listen, time.Second)
		absent := e != nil
		if probe != nil {
			probe.Close()
		}
		journal.Event("cleanup-listener", map[string]any{"address": cfg.Listen, "absent": absent})
		if !absent {
			t.Error("listener remains")
		}
	})
	client := &http.Client{Timeout: 5 * time.Second}
	request := func(method, path, principal string, want common.ErrorCode, payload ...string) map[string]any {
		t.Helper()
		var input io.Reader
		if len(payload) > 0 {
			input = strings.NewReader(payload[0])
		}
		req, err := http.NewRequest(method, "http://"+cfg.Listen+path, input)
		if err != nil {
			t.Fatal(err)
		}
		if input != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		if principal != "" {
			token := principal
			if !strings.HasSuffix(principal, "-key") {
				token, err = utility.SignUserJWT(principal, server.GetSecretKey())
				if err != nil {
					t.Fatal(err)
				}
			}
			req.Header.Set("Authorization", "Bearer "+token)
		}
		response, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer response.Body.Close()
		data, err := io.ReadAll(response.Body)
		if err != nil {
			t.Fatal(err)
		}
		decoder := json.NewDecoder(strings.NewReader(string(data)))
		decoder.UseNumber()
		var body map[string]any
		if err = decoder.Decode(&body); err != nil || body["code"] != json.Number(strings.TrimSpace(jsonNumberCode(want))) {
			t.Fatalf("business code status=%d body=%s want=%d", response.StatusCode, data, want)
		}
		return body
	}
	base := "/api/v1/agents/shared/sessions"
	request("GET", base, "", common.CodeUnauthorized)
	for _, actor := range []string{"owner", "owner-key"} {
		body := request("GET", base+"?page_size=1", actor, common.CodeSuccess)
		if body["total"] != json.Number("2") || len(body["data"].([]any)) != 1 || body["data"].([]any)[0].(map[string]any)["id"] != "s-b" {
			t.Fatal(body)
		}
	}
	for _, query := range []string{"?keywords=needle", "?keywords=feedback-only", "?keywords=attachment-only", "?id=other"} {
		body := request("GET", base+query, "owner", common.CodeSuccess)
		if body["total"] != json.Number("0") || len(body["data"].([]any)) != 0 {
			t.Fatal(body)
		}
	}
	for _, actor := range []string{"member", "admin"} {
		request("GET", base+"?exp_user_id=member", actor, common.CodeArgumentError)
		request("GET", base+"/s-a", actor, common.CodeNotFound)
		if request("DELETE", base+"/s-a", actor, common.CodeSuccess)["data"] != false {
			t.Fatal("another user's session deleted")
		}
		body := request("GET", base+"?user_id=foreign", actor, common.CodeSuccess)
		if body["total"] != json.Number("0") || len(body["data"].([]any)) != 0 {
			t.Fatal(body)
		}
	}
	if request("GET", base, "admin", common.CodeSuccess)["total"] != json.Number("0") {
		t.Fatal("admin received owner data")
	}
	names := request("GET", base+"?id=s-b&keywords=S-B&page_size=1", "member", common.CodeSuccess)
	if names["total"] != json.Number("1") || len(names["data"].([]any)) != 1 {
		t.Fatal(names)
	}
	entry := names["data"].([]any)[0].(map[string]any)
	if len(entry) != 2 || entry["id"] != "s-b" || entry["name"] != "s-b" {
		t.Fatal(entry)
	}
	next := request("GET", base+"?page_size=1&page=2", "member", common.CodeSuccess)
	if next["total"] != json.Number("1") || len(next["data"].([]any)) != 0 {
		t.Fatal(next)
	}
	request("GET", base+"/s-b", "member", common.CodeSuccess)
	for _, actor := range []string{"foreign", "invited", "revoked", "foreign-key"} {
		request("GET", base+"?user_id=owner", actor, common.CodeOperatingError)
		request("DELETE", base+"/s-a", actor, common.CodeOperatingError)
	}
	request("GET", "/api/v1/agents/private/sessions", "member", common.CodeOperatingError)
	request("GET", "/api/v1/agents/disabled/sessions", "owner", common.CodeOperatingError)
	for _, query := range []string{"?page=0", "?page_size=0", "?page_size=101", "?page_size=1&page_size=10", "?page=9223372036854775807&page_size=2", "?page=bad", "?page=1&page=2", "?page=%zz", "?page=1;page_size=2", "?page_size=1001", "?orderby=source", "?desc=garbage", "?from_date=2026-02-30", "?from_date=2026-10-30&to_date=2026-10-29"} {
		request("GET", base+query, "owner", common.CodeArgumentError)
	}
	body := request("GET", base+"?page=2&page_size=1&keywords=S-&from_date=2026-10-29&to_date=2026-10-29&dsl=false", "owner", common.CodeSuccess)
	row := body["data"].([]any)[0].(map[string]any)
	if body["total"] != json.Number("2") || row["id"] != "s-a" {
		t.Fatal(body)
	}
	if _, ok := row["dsl"]; ok {
		t.Fatal("dsl=false ignored")
	}
	offset := time.FixedZone("fixture-offset", -4*60*60)
	fromOffset, toOffset := stamp.In(offset).Format(time.RFC3339), stamp.Add(time.Second).In(offset).Format(time.RFC3339)
	body = request("GET", base+"?from_date="+url.QueryEscape(fromOffset)+"&to_date="+url.QueryEscape(toOffset), "owner", common.CodeSuccess)
	if body["total"] != json.Number("2") {
		t.Fatal("offset query mismatch against naive production timestamps", body)
	}
	body = request("GET", base+"?page_size=100&page=2", "owner", common.CodeSuccess)
	if body["total"] != json.Number("2") || len(body["data"].([]any)) != 0 {
		t.Fatal(body)
	}
	body = request("GET", base+"?user_id=foreign", "owner", common.CodeSuccess)
	if body["total"] != json.Number("1") || body["data"].([]any)[0].(map[string]any)["id"] != "s-a" {
		t.Fatal(body)
	}
	body = request("GET", base+"/s-a", "owner", common.CodeSuccess)
	row = body["data"].(map[string]any)
	if row["agent_id"] != "shared" || row["tokens"] != json.Number("9007199254740993") || row["dsl"].(map[string]any)["model_id"] != json.Number("9007199254740993") {
		t.Fatal(body)
	}
	messages := row["messages"].([]any)
	for _, message := range messages {
		if _, ok := message.(map[string]any)["prompt"]; ok {
			t.Fatal("prompt leaked")
		}
	}
	refs := messages[2].(map[string]any)["reference"].([]any)
	if len(refs) != 3 || refs[1].(map[string]any)["id"] != json.Number("0") || refs[2].(map[string]any)["doc_type"] != "image" || refs[0].(map[string]any)["citation_id"] != "1" || refs[1].(map[string]any)["citation_id"] != "3" || refs[2].(map[string]any)["citation_id"] != "4" {
		t.Fatal(refs)
	}
	for _, id := range []string{"s-chat", "s-other", "missing"} {
		request("GET", base+"/"+id, "owner", common.CodeNotFound)
		body = request("DELETE", base+"/"+id, "owner", common.CodeSuccess)
		if body["data"] != false {
			t.Fatal(body)
		}
	}
	if snapshot() != before {
		t.Fatal("denial/read changed stored sessions")
	}
	// A real DELETE issued before an injected ORM failure must roll back.
	if err = db.Callback().Delete().After("gorm:delete").Before("gorm:commit_or_rollback_transaction").Register("sessions-fail", func(tx *gorm.DB) { tx.AddError(errors.New("private SQL credential marker")) }); err != nil {
		t.Fatal(err)
	}
	body = request("DELETE", base+"/s-a", "owner", common.CodeServerError)
	if snapshot() != before || strings.Contains(body["message"].(string), "private") {
		t.Fatal("rollback/error redaction", body)
	}
	if err = db.Callback().Delete().Remove("sessions-fail"); err != nil {
		t.Fatal(err)
	}
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	if _, code, err := service.NewAgentService().DeleteAgentSessionItem(cancelled, "owner", "shared", "s-a"); err == nil || code != common.CodeServerError || snapshot() != before {
		t.Fatal("cancelled delete changed SQL", code, err)
	}
	body = request("DELETE", base+"/s-a", "owner-key", common.CodeSuccess)
	if body["data"] != true {
		t.Fatal(body)
	}
	var count int
	if err = reader.QueryRow("SELECT count(*) FROM t_ai_api4conversations WHERE id='s-a'").Scan(&count); err != nil || count != 0 {
		t.Fatal("independent delete readback", err, count)
	}
	if err = reader.QueryRow("SELECT count(*) FROM t_ai_api4conversations WHERE id IN ('s-chat','s-other','s-b','s-private','s-disabled')").Scan(&count); err != nil || count != 5 {
		t.Fatal("unrelated rows changed", err, count)
	}
	beforeCreate := snapshot()
	const draft = `{"components":{"begin":{"obj":{"component_name":"Begin","params":{"prologue":"draft"}},"downstream":["message"]},"message":{"obj":{"component_name":"Message","params":{"text":"ok"}},"upstream":["begin"]}},"history":[["user","private"]],"globals":{"sys.user_id":"old","exact_id":9007199254740993}}`
	if _, err := reader.Exec("UPDATE t_ai_user_canvases SET dsl=$1::jsonb WHERE id='shared'", draft); err != nil {
		t.Fatal(err)
	}
	request("POST", base, "", common.CodeUnauthorized, "{}")
	for _, principal := range []string{"foreign", "foreign-key", "invited", "member", "admin", "revoked"} {
		request("POST", base, principal, common.CodeOperatingError, "{}")
	}
	for _, payload := range []string{`{"user_id":"foreign"}`, `{"source":"chat"}`, `{"dsl":{}}`, `{"release":"true"}`, `{"name":null}`, `{"name":"a","name":"b"}`} {
		request("POST", base, "owner", common.CodeArgumentError, payload)
	}
	request("POST", base, "owner", common.CodeConflict, `{"release":true}`)
	if snapshot() != beforeCreate {
		t.Fatal("failed session creation changed SQL")
	}
	journal.Event("reserve-session-version", map[string]any{"table": "t_ai_user_canvas_version", "id": "released"})
	if _, err := reader.Exec("INSERT INTO t_ai_user_canvas_version (id,user_canvas_id,release,title,dsl) VALUES ('released','shared',true,'v1',$1::jsonb)", strings.Replace(draft, "draft", "published", 1)); err != nil {
		t.Fatal(err)
	}
	if _, code, err := service.NewAgentService().CreateAgentSession(cancelled, "owner", "shared", service.CreateAgentSessionRequest{}); err == nil || code != common.CodeServerError || snapshot() != beforeCreate {
		t.Fatal("cancelled create changed SQL", code, err)
	}
	if err := db.Callback().Create().After("gorm:create").Before("gorm:commit_or_rollback_transaction").Register("session-create-fail", func(tx *gorm.DB) { tx.AddError(errors.New("private SQL credential marker")) }); err != nil {
		t.Fatal(err)
	}
	body = request("POST", base, "owner", common.CodeServerError, "{}")
	if snapshot() != beforeCreate || strings.Contains(body["message"].(string), "private") {
		t.Fatal("create rollback/redaction", body)
	}
	if err := db.Callback().Create().Remove("session-create-fail"); err != nil {
		t.Fatal(err)
	}
	created := make([]string, 0, 2)
	for _, tc := range []struct{ principal, payload, prologue, title string }{
		{"owner", `{"name":"repeat","release":false}`, "draft", ""},
		{"owner-key", `{"name":"repeat","release":true}`, "published", "v1"},
	} {
		body = request("POST", base, tc.principal, common.CodeSuccess, tc.payload)
		session := body["data"].(map[string]any)
		id := session["id"].(string)
		created = append(created, id)
		if len(id) != 32 || session["name"] != "repeat" || session["agent_id"] != "shared" || session["exp_user_id"] != "owner" || session["round"] != json.Number("0") {
			t.Fatal("invalid session", session)
		}
		msgs := session["messages"].([]any)
		if len(msgs) != 1 || msgs[0].(map[string]any)["role"] != "assistant" || msgs[0].(map[string]any)["content"] != tc.prologue {
			t.Fatal("prologue", msgs)
		}
		var ok bool
		if err := reader.QueryRow(`SELECT user_id=exp_user_id AND exp_user_id='owner' AND source='agent' AND dialog_id='shared'
			AND name='repeat' AND round=0 AND reference='[]'::jsonb AND message->0->>'content'=$2 AND COALESCE(version_title,'')=$3
			AND dsl->'history'='[]'::jsonb AND NOT (dsl->'globals' ? 'sys.user_id') AND dsl#>>'{globals,exact_id}'='9007199254740993'
			FROM t_ai_api4conversations WHERE id=$1`, id, tc.prologue, tc.title).Scan(&ok); err != nil || !ok {
			t.Fatal("session readback", tc.prologue, err)
		}
		read := request("GET", base+"/"+id, "owner", common.CodeSuccess)
		if read["data"].(map[string]any)["id"] != id {
			t.Fatal("detail", read)
		}
	}
	names = request("GET", base+"?user_id=owner", "owner", common.CodeSuccess)
	if names["total"] != json.Number("2") || created[0] == created[1] {
		t.Fatal("session names", names)
	}
	for _, item := range names["data"].([]any) {
		entry := item.(map[string]any)
		if entry["messages"] == nil || entry["name"] != "repeat" || (entry["id"] != created[0] && entry["id"] != created[1]) {
			t.Fatal("name projection", entry)
		}
	}
	for _, id := range created {
		request("DELETE", base+"/"+id, "owner", common.CodeSuccess)
	}
	if snapshot() != beforeCreate {
		t.Fatal("session creation cleanup mismatch")
	}
	journal.Event("create-session-readback", map[string]any{"owner": true, "release": true, "draft": true, "duplicate_titles": true, "rollback": true, "cancelled": true, "created": created})
	journal.Event("http-sql-readback", map[string]any{"jwt_api_tokens": true, "tenant_actor_team_access": true, "source_agent_binding": true, "stable_pagination_total": true, "filters_dates_dsl": true, "legacy_chunks_bigints": true, "prompt_redaction_nonmutation": true, "delete_rollback_cancellation_independent_readback": true})
}

func jsonNumberCode(code common.ErrorCode) string { raw, _ := json.Marshal(code); return string(raw) }
