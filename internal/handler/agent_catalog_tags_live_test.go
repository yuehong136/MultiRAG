package handler_test

import (
	datasetsvc "multirag/internal/service/dataset"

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
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"net/http/httptest"
)

// Actual handler/HTTP/PostgreSQL acceptance; principal injection is controlled.
// Production Router JWT/API authentication is a separate integration check.
func TestAgentCatalogTagsScratchPostgres(t *testing.T) {
	path := os.Getenv("MULTIRAG_AGENT_CATALOG_CONFIG")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("private Agent catalogue config required")
		}
		t.Skip("requires scratch PostgreSQL")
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
	if err != nil || !agentSessionsLocalPostgres(u.Host) || cfg.PGEndpoint != u.Host || !strings.HasPrefix(cfg.Listen, "127.0.0.1:") {
		t.Fatal("explicit TCP endpoints required")
	}
	admin, err := sql.Open("pgx", cfg.AdminDSN)
	if err != nil {
		t.Fatal("admin connection")
	}
	t.Cleanup(func() { admin.Close() })
	name := "multirag_after98_a_" + strings.ReplaceAll(uuid.NewString(), "-", "")[:16]
	journal.Event("reserve-database", map[string]any{"endpoint": u.Host, "database": name, "config_file": path, "tables": []string{"t_ai_compilation_template_groups", "t_ai_user_canvases", "t_ai_canvas_templates", "t_ai_user_canvas_version", "t_ai_users", "t_ai_tenants", "t_ai_user_tenants"}})
	var present bool
	if err = admin.QueryRow("SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname=$1)", name).Scan(&present); err != nil || present {
		t.Fatal("database absence precondition", err)
	}
	t.Cleanup(func() {
		_, dropErr := admin.Exec(`DROP DATABASE IF EXISTS "` + name + `" WITH (FORCE)`)
		readErr := admin.QueryRow("SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname=$1)", name).Scan(&present)
		journal.Event("cleanup-database", map[string]any{"endpoint": cfg.PGEndpoint, "database": name, "absent": !present, "drop_ok": dropErr == nil, "read_ok": readErr == nil})
		if dropErr != nil || readErr != nil || present {
			t.Error("database cleanup", dropErr, readErr)
		}
	})
	if _, err = admin.Exec(`CREATE DATABASE "` + name + `"`); err != nil {
		t.Fatal("create database", err)
	}
	u.Path = "/" + name
	db, err := gorm.Open(postgres.Open(u.String()), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("scratch connect")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	reader, err := sql.Open("pgx", u.String())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = old })
	if err = db.AutoMigrate(&entity.UserCanvas{}, &entity.CanvasTemplate{}, &entity.UserCanvasVersion{}, &entity.User{}, &entity.Tenant{}, &entity.UserTenant{}); err != nil {
		t.Fatal(err)
	}
	ids := []string{"owned", "team", "other", "moved"}
	journal.Event("reserve-rows", map[string]any{"database": name, "canvases": ids, "templates": []string{"template-a", "template-b", "template-old"}, "versions": []string{"version-owned"}, "principals": []string{"owner", "reader", "foreign"}})
	active := "1"
	for _, id := range []string{"owner", "reader", "foreign"} {
		if err = db.Create(&entity.User{ID: id, Nickname: "name-" + id, Email: id + "@example.invalid", Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err = db.Create(&entity.Tenant{ID: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err = db.Create(&entity.UserTenant{ID: "joined", UserID: "owner", TenantID: "foreign", Role: "normal", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	stamp := int64(1)
	for _, id := range ids {
		owner := "owner"
		permission := "me"
		if id == "team" {
			owner = "foreign"
			permission = "team"
		}
		title := "Quarter " + id
		tags := "protected"
		kind := "chat"
		if id == "team" {
			tags = "protected, 100%_[x],protected"
			kind = "workflow"
		}
		if err = db.Create(&entity.UserCanvas{ID: id, UserID: owner, Title: &title, Permission: permission, Tags: tags, CanvasType: &kind, DSL: entity.JSONMap{"id": id}, Release: true, BaseModel: entity.BaseModel{UpdateTime: &stamp}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err = db.Create(&entity.UserCanvasVersion{ID: "version-owned", UserCanvasID: "owned", DSL: entity.JSONMap{"saved": true}}).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"template-b", "template-a", "template-old"} {
		created := int64(100)
		if id == "template-old" {
			created = 1
		}
		if err = db.Create(&entity.CanvasTemplate{ID: id, Title: entity.JSONMap{"zh": "标题", "en": "Title"}, Description: entity.JSONMap{"en": "Description"}, DSL: entity.JSONMap{"nodes": []any{"starter"}, "llm_id": "", "tools": []any{map[string]any{"llm_id": "already-bound"}}}, BaseModel: entity.BaseModel{CreateTime: &created}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	snapshot := func(table, id string) string {
		t.Helper()
		var result string
		if err := reader.QueryRow("SELECT row_to_json(r)::text FROM "+table+" r WHERE id=$1", id).Scan(&result); err != nil {
			t.Fatal(err)
		}
		return result
	}
	unchangedFields := func(raw string) map[string]any {
		t.Helper()
		var fields map[string]any
		if err := json.Unmarshal([]byte(raw), &fields); err != nil {
			t.Fatal(err)
		}
		for _, key := range []string{"tags", "update_time", "update_date"} {
			delete(fields, key)
		}
		return fields
	}
	versionBefore := snapshot("t_ai_user_canvas_version", "version-owned")
	otherBefore := snapshot("t_ai_user_canvases", "other")
	gin.SetMode(gin.TestMode)
	r := gin.New()
	r.Use(func(c *gin.Context) {
		if id := strings.TrimPrefix(c.GetHeader("Authorization"), "fixture:"); id != "" {
			c.Set("user", &entity.User{ID: id})
		}
	})
	h := handler.NewAgentHandler(service.NewAgentService())
	r.GET("/api/v1/agents/templates", h.ListTemplates)
	r.GET("/api/v1/agents", h.ListAgents)
	r.GET("/api/v1/agents/tags", h.ListAgentTags)
	r.GET("/api/v1/agents/:agent_id/versions", h.ListAgentVersions)
	r.PUT("/api/v1/agents/:agent_id/tags", h.UpdateAgentTags)
	journal.Event("reserve-listener", map[string]any{"network": "tcp4", "address": cfg.Listen, "pid": os.Getpid()})
	listener, err := net.Listen("tcp4", cfg.Listen)
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: r, ReadHeaderTimeout: time.Second}
	done := make(chan error, 1)
	go func() { done <- server.Serve(listener) }()
	t.Cleanup(func() {
		server.Close()
		serveErr := <-done
		if !errors.Is(serveErr, http.ErrServerClosed) {
			t.Error(serveErr)
		}
		probe, e := net.DialTimeout("tcp4", cfg.Listen, time.Second)
		absent := e != nil
		if probe != nil {
			probe.Close()
		}
		journal.Event("cleanup-listener", map[string]any{"address": cfg.Listen, "absent": absent})
		if !absent {
			t.Error("listener still present")
		}
	})
	client := &http.Client{Timeout: 5 * time.Second}
	request := func(method, path, body, caller string) map[string]any {
		t.Helper()
		req, e := http.NewRequest(method, "http://"+cfg.Listen+path, strings.NewReader(body))
		if e != nil {
			t.Fatal(e)
		}
		if caller != "" {
			req.Header.Set("Authorization", "fixture:"+caller)
		}
		req.Header.Set("Content-Type", "application/json")
		resp, e := client.Do(req)
		if e != nil {
			t.Fatal(e)
		}
		defer resp.Body.Close()
		raw, e := io.ReadAll(resp.Body)
		if e != nil {
			t.Fatal(e)
		}
		var result map[string]any
		if resp.StatusCode != 200 || json.Unmarshal(raw, &result) != nil {
			t.Fatalf("HTTP status/body %d %s", resp.StatusCode, raw)
		}
		return result
	}
	base := "/api/v1/agents"
	assertCode := func(body map[string]any, want common.ErrorCode) {
		t.Helper()
		if body["code"] != float64(want) {
			t.Fatalf("business response %+v want %d", body, want)
		}
	}
	t.Run("CompilationGroups", func(t *testing.T) {
		const category = "compilation_template_group"
		list := func(query string, total int) []any {
			t.Helper()
			body := request("GET", base+query, "", "owner")
			assertCode(body, common.CodeSuccess)
			data := body["data"].(map[string]any)
			if data["total"] != float64(total) {
				t.Fatalf("wrong count for %s: %+v", query, data)
			}
			return data["canvas"].([]any)
		}
		for _, query := range []string{"page=", "page=-1", "page_size=0", "page=1.0", "page_size=101", "page_size=1&page_size=10", "page=9223372036854775807&page_size=2"} {
			assertCode(request("GET", base+"?"+query, "", "owner"), common.CodeArgumentError)
		}
		list("", 4)
		assertCode(request("GET", base+"?canvas_category="+category, "", "owner"), common.CodeServerError)
		if _, err := reader.Exec(`CREATE TABLE t_ai_compilation_template_groups (
            id varchar(32) PRIMARY KEY,tenant_id varchar(32) NOT NULL,name varchar(128) NOT NULL,
            description varchar(1024),scope varchar(16),templates jsonb,create_time bigint,update_time bigint
        )`); err != nil {
			t.Fatal(err)
		}
		if _, err := reader.Exec(`INSERT INTO t_ai_compilation_template_groups VALUES
            ('first','owner','A%_ Quarter','Template','file','[{"prompt":"never-inline"}]',0,9999999999999),
            ('owned','owner','Quarter owned','Template','dataset','[]',10,1),
            ('private','foreign','Secret','Secret','file','[]',11,9999999999999)`); err != nil {
			t.Fatal(err)
		}
		beforeGroup := snapshot("t_ai_compilation_template_groups", "first")
		groups := list("?canvas_category="+category, 2)
		row := groups[0].(map[string]any)
		if row["name"] != "A%_ Quarter" || row["title"] != row["name"] || row["type"] != category || row["tenant_id"] != "owner" || row["scope"] != "file" || row["template_count"] != float64(1) || row["templates"] != nil || row["dsl"] != nil {
			t.Fatal(row)
		}
		if len(list("?keywords="+url.QueryEscape("%_ q"), 1)) != 1 {
			t.Fatal("literal text was not matched")
		}
		list("?owner_ids=foreign", 1)
		list("?owner_ids=owner,foreign", 6)
		list("?owner_ids=foreign&canvas_category="+category, 0)
		list("?tags=protected", 4)
		list("?canvas_type=chat", 3)
		list("?canvas_category=agent_canvas,dataflow_canvas", 4)
		list("?canvas_category=agent_canvas,"+category, 6)
		list("?canvas_category="+category+"&tags=protected", 0)
		assertCode(request("GET", base+"?canvas_category="+category+",bad", "", "owner"), common.CodeArgumentError)
		assertCode(request("GET", base+"?canvas_category="+category+"&owner_ids=reader", "", "owner"), common.CodeOperatingError)
		seen := map[string]bool{}
		for page := 1; page <= 7; page++ {
			rows := list("?page_size=1&page="+strconv.Itoa(page), 6)
			if page == 7 {
				if len(rows) != 0 {
					t.Fatal("nonempty final page")
				}
				break
			}
			if len(rows) != 1 {
				t.Fatal(rows)
			}
			item := rows[0].(map[string]any)
			key := item["type"].(string) + ":" + item["id"].(string)
			if seen[key] || key == category+":private" || (page == 1 && key != category+":first") {
				t.Fatal(page, key)
			}
			seen[key] = true
		}
		if !seen["agent:owned"] || !seen[category+":owned"] || snapshot("t_ai_compilation_template_groups", "first") != beforeGroup {
			t.Fatal("catalog identity or mutation", seen)
		}
		if _, err := reader.Exec("ALTER TABLE t_ai_compilation_template_groups RENAME COLUMN scope TO missing_scope"); err != nil {
			t.Fatal(err)
		}
		assertCode(request("GET", base, "", "owner"), common.CodeServerError)
		list("?canvas_category=agent_canvas", 4)
		if _, err := reader.Exec("DROP TABLE t_ai_compilation_template_groups"); err != nil {
			t.Fatal(err)
		}
	})
	assertCode(request("GET", base+"/templates", "", ""), common.CodeUnauthorized)
	result := request("GET", base+"/templates", "", "owner")
	assertCode(result, common.CodeSuccess)
	rows := result["data"].([]any)
	if len(rows) != 3 {
		t.Fatal(result)
	}
	for i, id := range []string{"template-a", "template-b", "template-old"} {
		row := rows[i].(map[string]any)
		if row["id"] != id || row["title"].(map[string]any)["zh"] != "标题" || row["dsl"] == nil {
			t.Fatal("locale/DSL/order", row)
		}
		dsl := row["dsl"].(map[string]any)
		if dsl["llm_id"] != "" || dsl["tools"].([]any)[0].(map[string]any)["llm_id"] != "already-bound" {
			t.Fatalf("Template model fields were changed: %+v", dsl)
		}
	}
	before := snapshot("t_ai_user_canvases", "owned")
	for _, payload := range []string{`{}`, `{"tags":null}`, `{"tags":1}`, `{"tags":{}}`, `{"tags":[1]}`, `{"tags":[null]}`, `{"tags":[],"owner":"foreign"}`, `{"tags":[],"tags":["x"]}`, `{"Tags":["x"]}`, `{"tags":[],"Tags":["x"]}`, `{"tags":[]} {}`} {
		assertCode(request("PUT", base+"/owned/tags", payload, "owner"), common.CodeArgumentError)
		if snapshot("t_ai_user_canvases", "owned") != before {
			t.Fatal("invalid payload wrote")
		}
	}
	assertCode(request("PUT", base+"/owned/tags", `{"tags":[]}`, ""), common.CodeUnauthorized)
	teamBefore := snapshot("t_ai_user_canvases", "team")
	for _, tc := range []struct{ id, caller string }{{"owned", "foreign"}, {"team", "reader"}, {"missing", "owner"}} {
		denied := request("PUT", base+"/"+tc.id+"/tags", `{"tags":["denied"]}`, tc.caller)
		assertCode(denied, common.CodeOperatingError)
		if denied["data"] != false {
			t.Fatal("denial boolean response", denied)
		}
	}
	if snapshot("t_ai_user_canvases", "owned") != before || snapshot("t_ai_user_canvases", "team") != teamBefore {
		t.Fatal("denied write")
	}
	result = request("PUT", base+"/owned/tags", `{"tags":[" ML ","ml","Data,Science","中文"]}`, "owner")
	assertCode(result, common.CodeSuccess)
	if result["data"] != true {
		t.Fatal(result)
	}
	var tags string
	var updated int64
	if err = reader.QueryRow("SELECT tags,update_time FROM t_ai_user_canvases WHERE id='owned'").Scan(&tags, &updated); err != nil || tags != "ML,Data Science,中文" || updated <= stamp {
		t.Fatal("independent success/time readback", tags, updated, err)
	}
	beforeFields, _ := json.Marshal(unchangedFields(before))
	afterFields, _ := json.Marshal(unchangedFields(snapshot("t_ai_user_canvases", "owned")))
	if string(beforeFields) != string(afterFields) {
		t.Fatal("tags update changed other columns")
	}
	for _, payload := range []string{`{"tags":[]}`, `{"tags":[]}`} {
		assertCode(request("PUT", base+"/owned/tags", payload, "owner"), common.CodeSuccess)
		if err = reader.QueryRow("SELECT tags FROM t_ai_user_canvases WHERE id='owned'").Scan(&tags); err != nil || tags != "" {
			t.Fatal("explicit empty did not clear", tags, err)
		}
	}
	assertCode(request("PUT", base+"/owned/tags", `{"tags":" a, b, A,, "}`, "owner"), common.CodeSuccess)
	if err = reader.QueryRow("SELECT tags FROM t_ai_user_canvases WHERE id='owned'").Scan(&tags); err != nil || tags != "a,b" {
		t.Fatal(tags, err)
	}
	// Persisted owner transfer invalidates an earlier owner read; team readability never grants mutation.
	if _, err = reader.Exec("UPDATE t_ai_user_canvases SET user_id='foreign' WHERE id='moved'"); err != nil {
		t.Fatal(err)
	}
	moved := snapshot("t_ai_user_canvases", "moved")
	assertCode(request("GET", base+"/tags", "", ""), common.CodeUnauthorized)
	assertCode(request("GET", base+"?tags=a&tags=b", "", "owner"), common.CodeArgumentError)
	assertCode(request("GET", base+"?owner_ids=reader&tags=a", "", "owner"), common.CodeOperatingError)
	for _, test := range []struct {
		filter, actor string
		total         int
	}{
		{"?tags=a,protected&page=1&page_size=1", "owner", 3},
		{"?tags=protect", "owner", 0}, {"?tags=%25", "owner", 0},
		{"?tags=%20a,%20b,%20&canvas_type=chat", "owner", 1},
		{"?tags=protected&owner_ids=foreign", "owner", 1},
		{"?tags=protected", "reader", 0}, {"?owner_ids=", "owner", 0},
		{"?canvas_type=workflow&tags=" + url.QueryEscape("100%_[x]"), "owner", 1},
	} {
		got := request("GET", base+test.filter, "", test.actor)
		assertCode(got, common.CodeSuccess)
		data := got["data"].(map[string]any)
		rows := data["canvas"].([]any)
		if data["total"] != float64(test.total) || len(rows) != min(test.total, 1) {
			t.Fatalf("%s: %+v", test.filter, data)
		}
		if strings.Contains(test.filter, "workflow") {
			row := rows[0].(map[string]any)
			if row["id"] != "team" || row["nickname"] != "name-foreign" || row["user_id"] != "foreign" || row["tenant_id"] != "foreign" || row["tags"] != "protected, 100%_[x],protected" || row["dsl"] != nil {
				t.Fatal("projection", row)
			}
		}
	}
	checkCounts := func(actor, expected string) {
		t.Helper()
		got := request("GET", base+"/tags?canvas_category=agent_canvas", "", actor)
		assertCode(got, common.CodeSuccess)
		raw, _ := json.Marshal(got["data"])
		if string(raw) != expected {
			t.Fatalf("actor=%s tags=%s", actor, raw)
		}
	}
	checkCounts("owner", `[{"count":2,"tag":"protected"},{"count":1,"tag":"100%_[x]"},{"count":1,"tag":"a"},{"count":1,"tag":"b"}]`)
	checkCounts("reader", "[]")
	// Omitting the category includes visible ingestion pipelines but never
	// unshared ones. The list, count and tag facets must agree.
	journal.Event("reserve-pipeline-rows", map[string]any{"table": "t_ai_user_canvases", "ids": []string{"pipe", "secret"}})
	for _, item := range []struct{ id, permission string }{{"pipe", "team"}, {"secret", "me"}} {
		if err = db.Create(&entity.UserCanvas{ID: item.id, UserID: "foreign", CanvasCategory: "dataflow_canvas", Permission: item.permission, Tags: "ingestion,ingestion,a"}).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		query string
		total int
	}{{"", 4}, {"?canvas_category=agent_canvas", 3}, {"?canvas_category=dataflow_canvas", 1}, {"?tags=ingestion", 1}} {
		got := request("GET", base+tc.query, "", "owner")
		assertCode(got, common.CodeSuccess)
		data := got["data"].(map[string]any)
		items := data["canvas"].([]any)
		if data["total"] != float64(tc.total) || len(items) != tc.total {
			t.Fatal(tc.query, data)
		}
		for _, item := range items {
			if item.(map[string]any)["id"] == "secret" {
				t.Fatal("private pipeline was exposed")
			}
		}
	}
	assertCode(request("GET", base+"?canvas_category=bad", "", "owner"), common.CodeArgumentError)
	checkCounts("owner", `[{"count":2,"tag":"protected"},{"count":1,"tag":"100%_[x]"},{"count":1,"tag":"a"},{"count":1,"tag":"b"}]`)
	tagsByType := request("GET", base+"/tags", "", "owner")
	assertCode(tagsByType, common.CodeSuccess)
	if raw, _ := json.Marshal(tagsByType["data"]); !strings.Contains(string(raw), `{"count":1,"tag":"ingestion"}`) {
		t.Fatalf("pipeline tag missing %s", raw)
	}
	if raw, _ := json.Marshal(tagsByType["data"]); !strings.Contains(string(raw), `{"count":2,"tag":"a"}`) {
		t.Fatalf("cross-category tag count missing %s", raw)
	}
	checkPipelineCounts := func(want string) {
		t.Helper()
		got := request("GET", base+"/tags?canvas_category=dataflow_canvas", "", "owner")
		assertCode(got, common.CodeSuccess)
		if raw, _ := json.Marshal(got["data"]); string(raw) != want {
			t.Fatalf("pipeline tags got %s, want %s", raw, want)
		}
	}
	checkPipelineCounts(`[{"count":1,"tag":"a"},{"count":1,"tag":"ingestion"}]`)
	for category, want := range map[string]int{"": 4, "agent_canvas": 2, "dataflow_canvas": 2} {
		result, err := dao.NewUserCanvasDAO().GetList(t.Context(), dao.DB, "foreign", 0, 0, "id", true, "", "", category, "")
		if err != nil || len(result) != want {
			t.Fatal(category, result, err)
		}
	}
	// The same title and tag match the current user, a public and a private
	// canvas on a joined team, and a public canvas on an unrelated team.
	journal.Event("reserve-rows", map[string]any{"canvases": []string{"unrelated"}})
	title := "Quarter D"
	if err = db.Create(&entity.UserCanvas{ID: "unrelated", UserID: "reader", Title: &title, Permission: "team", Tags: "protected"}).Error; err != nil {
		t.Fatal(err)
	}
	filter := base + "?keywords=Quarter&tags=protected&orderby=title&desc=false&page_size=1"
	checkOwner := func(query string, total int, first string) {
		t.Helper()
		got := request("GET", filter+query, "", "owner")
		assertCode(got, common.CodeSuccess)
		data := got["data"].(map[string]any)
		rows := data["canvas"].([]any)
		if data["total"] != float64(total) || len(rows) != min(total, 1) || len(rows) > 0 && rows[0].(map[string]any)["id"] != first {
			t.Fatal(query, data)
		}
	}
	checkOwner("&page=1", 2, "other")
	checkOwner("&page=1&owner_ids=", 0, "")
	checkOwner("&page=1&owner_ids=foreign", 1, "team")
	checkOwner("&page=1&owner_ids=owner", 1, "other")
	checkOwner("&page=2&owner_ids=owner,foreign", 2, "team")
	assertCode(request("GET", filter+"&page=1&owner_ids=owner,reader", "", "owner"), common.CodeOperatingError)
	if _, err = reader.Exec("UPDATE t_ai_user_tenants SET status='0' WHERE id='joined'"); err != nil {
		t.Fatal(err)
	}
	checkCounts("owner", `[{"count":1,"tag":"a"},{"count":1,"tag":"b"},{"count":1,"tag":"protected"}]`)
	checkPipelineCounts("[]")
	checkOwner("&page=1", 1, "other")
	assertCode(request("GET", filter+"&page=1&owner_ids=foreign", "", "owner"), common.CodeOperatingError)
	afterRevoke := request("GET", base+"?tags=ingestion", "", "owner")
	assertCode(afterRevoke, common.CodeSuccess)
	if afterRevoke["data"].(map[string]any)["total"] != float64(0) {
		t.Fatal("revoked pipeline visible")
	}
	journal.Event("visible-pipeline", map[string]any{"omitted": 4, "explicit_agent": 3, "explicit_dataflow": 1, "private": 0, "revoked": 0})
	journal.Event("visible-tags", map[string]any{"literal_csv": true, "owner_ids": true, "revoked": true, "pagination": true, "canvas_type": true})
	assertCode(request("PUT", base+"/moved/tags", `{"tags":["stale-owner"]}`, "owner"), common.CodeOperatingError)
	if snapshot("t_ai_user_canvases", "moved") != moved {
		t.Fatal("stale owner wrote")
	}
	before = snapshot("t_ai_user_canvases", "owned")
	if err = db.Callback().Update().Before("gorm:update").Register("after98_fail", func(tx *gorm.DB) { tx.AddError(errors.New("private SQL credential marker")) }); err != nil {
		t.Fatal(err)
	}
	result = request("PUT", base+"/owned/tags", `{"tags":["rollback"]}`, "owner")
	assertCode(result, common.CodeServerError)
	if strings.Contains(result["message"].(string), "private") || snapshot("t_ai_user_canvases", "owned") != before {
		t.Fatal("failure leak/write", result)
	}
	if err = db.Callback().Update().Remove("after98_fail"); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	_, code, err := service.NewAgentService().UpdateAgentTags(ctx, "owner", "owned", []string{"cancelled"})
	if err == nil || code != common.CodeServerError || snapshot("t_ai_user_canvases", "owned") != before {
		t.Fatal("cancelled request wrote", code, err)
	}
	if snapshot("t_ai_user_canvas_version", "version-owned") != versionBefore || snapshot("t_ai_user_canvases", "other") != otherBefore {
		t.Fatal("unrelated/version changed")
	}
	if err = db.Where("1=1").Delete(&entity.CanvasTemplate{}).Error; err != nil {
		t.Fatal(err)
	}
	result = request("GET", base+"/templates", "", "owner")
	assertCode(result, common.CodeSuccess)
	if len(result["data"].([]any)) != 0 {
		t.Fatal("empty catalogue shape", result)
	}
	testMCPAuthenticatedCatalog(t, db, journal)
	journal.Event("http-sql-readback", map[string]any{"templates_multilingual_dsl_stable": true, "strict_tags": true, "owner_only": true, "timestamp": updated, "explicit_empty": true, "rollback": true, "cancellation": true, "versions_other_canvas_unchanged": true, "principal": "controlled middleware; production Router/JWT separately"})
}

// Exercise Router.Setup with real API credentials and tenant membership.
func testMCPAuthenticatedCatalog(t *testing.T, db *gorm.DB, journal *testsupport.CaseJournal) {
	journal.Event("reserve-mcp-catalog", map[string]any{"tables": []string{"t_ai_api_tokens", "t_ai_knowledgebases", "t_ai_dialogs"}, "owner": "owner", "other": "foreign"})
	previous := local.GetAdminStatus()
	local.SetAdminStatus(0, "MCP catalog test")
	t.Cleanup(func() { local.SetAdminStatus(previous.Status, previous.Reason) })
	if err := db.AutoMigrate(&entity.APIToken{}, &entity.Knowledgebase{}, &entity.Chat{}); err != nil {
		t.Fatal(err)
	}
	token, beta := uuid.NewString(), uuid.NewString()
	if err := db.Model(&entity.User{}).Where("id=?", "owner").Update("access_token", uuid.NewString()).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.APIToken{TenantID: "owner", Token: token, Beta: &beta}).Error; err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, id := range []string{"owner", "foreign"} {
		if err := db.Create(&entity.UserTenant{ID: "own-" + id, UserID: id, TenantID: id, Role: "owner", Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := db.Create(&entity.Knowledgebase{ID: "kb-" + id, Name: "dataset-" + id, TenantID: id, CreatedBy: id, EmbdID: "model-" + id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := db.Create(&entity.Chat{ID: "chat-" + id, Name: &id, TenantID: id, PromptConfig: entity.JSONMap{}, LLMSetting: entity.JSONMap{}, KBIDs: entity.JSONSlice{}, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	ds := datasetsvc.NewDatasetService()
	ds.Retrieval = service.NewChunkService()
	app := gin.New()
	routes := router.NewRouter(handler.NewAuthHandler(), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil)
	routes.SetMCPServerHandler(handler.NewMCPServerHandler(ds.ListMCPDatasets, service.NewChatService().ListMCPChats, ds.MCPRetrieval))
	routes.Setup(app)
	call := func(auth, body string, want int) string {
		t.Helper()
		req := httptest.NewRequest("POST", "/api/v1/mcp", strings.NewReader(body))
		if auth != "" {
			req.Header.Set("Authorization", "Bearer "+auth)
		}
		w := httptest.NewRecorder()
		app.ServeHTTP(w, req)
		if w.Code != want {
			t.Fatalf("status=%d want=%d", w.Code, want)
		}
		return w.Body.String()
	}
	for _, invalid := range []string{"", beta, "invalid"} {
		call(invalid, `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`, 401)
	}
	for tool, id := range map[string]string{"list_datasets": "kb-owner", "list_chats": "chat-owner"} {
		body := call(token, `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"`+tool+`"}}`, 200)
		if !strings.Contains(body, id) || strings.Contains(body, "foreign") {
			t.Fatalf("catalog: %s", body)
		}
	}
	denied := call(token, `{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"multirag_retrieval","arguments":{"question":"lookup","dataset_ids":["kb-foreign"]}}}`, 200)
	if !strings.Contains(denied, `"isError":true`) || strings.Contains(denied, "foreign") {
		t.Fatalf("cross-tenant request: %s", denied)
	}
	if body := call(token, `{"jsonrpc":"2.0","method":"notifications/initialized"}`, 202); body != "" {
		t.Fatal(body)
	}
	call(token, strings.Repeat(" ", 1<<20+1), 400)
	journal.Event("mcp-auth", map[string]any{"anonymous_beta_invalid_denied": true, "sql_api_token": true, "foreign_denied": true})
}
