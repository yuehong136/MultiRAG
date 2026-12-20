package service

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"maps"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

func TestMCPDiscoveryValidation(t *testing.T) {
	for _, raw := range []string{`{"headers":{"Authorization":null}}`, `{"headers":{"X":1}}`, `{"headers":{"X":"one","X":"two"}}`} {
		var req MCPDiscoveryRequest
		if json.Unmarshal([]byte(raw), &req) == nil {
			t.Fatal("invalid header accepted", raw)
		}
	}
	var empty MCPDiscoveryRequest
	if json.Unmarshal([]byte(`{"headers":{"X":""}}`), &empty) != nil || empty.Headers["X"] != "" {
		t.Fatal("explicit empty string rejected")
	}

	vars, err := mcpStringMap(map[string]any{"zero": float64(0), "flag": false, "object": map[string]any{}, "tools": map[string]any{}}, true)
	if err != nil || vars["zero"] != "0" || vars["flag"] != "False" || len(vars) != 2 {
		t.Fatal("JSON scalar template values lost", vars, err)
	}
	for _, value := range []float64{-1, 61, 10000} {
		if _, err := mcpDiscoveryTimeout(value); err == nil {
			t.Fatal("unbounded timeout accepted")
		}
	}
	for _, raw := range []string{`null`, `{"type":"stdio","url":"https://example.com"}`, `{"type":"sse","url":"https://example.com","headers":{"X":1}}`} {
		if _, _, err := decodeMCPImport("name", json.RawMessage(raw), 10); err == nil {
			t.Fatal("invalid config accepted", raw)
		}
	}
	if _, _, err := decodeMCPImport("name", json.RawMessage(`{"type":"sse","url":"https://example.com","headers":{"Authorization":"${token}"},"token":"value"}`), 0); err != nil {
		t.Fatal(err)
	}
}

// A true scratch PostgreSQL transaction/readback test. Remote discovery is the
// explicit injected boundary; utility tests exercise real HTTP/SSE transports.
func TestMCPDiscoverySQL(t *testing.T) {
	dsn := os.Getenv("MULTIRAG_MCP_POSTGRES_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned MCP scratch database required")
		}
		t.Skip("requires owned MCP scratch")
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Discard})
	if err != nil {
		t.Fatal("scratch connection failed")
	}
	pool, _ := db.DB()
	defer pool.Close()
	read, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer read.Close()
	var dbname string
	if err := read.QueryRow("SELECT current_database()").Scan(&dbname); err != nil || dbname != "multirag_after98_s_20261029" {
		t.Fatal("unowned database")
	}
	previous := dao.DB
	dao.DB = db
	defer func() { dao.DB = previous }()
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.User{}, &entity.UserTenant{}, &entity.MCPServer{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, id := range []string{"s-owner", "s-other", "s-inactive", "s-member"} {
		if err := db.Create(&entity.User{ID: id, Email: id + "@test.invalid", Nickname: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := db.Create(&entity.Tenant{ID: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		role := "owner"
		if id == "s-member" {
			role = "normal"
		}
		if err := db.Create(&entity.UserTenant{ID: id, UserID: id, TenantID: id, Role: role, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := db.Model(&entity.Tenant{}).Where("id = ?", "s-inactive").Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	calls := 0
	var lastTimeout time.Duration
	s := NewMCPService()
	s.fetchMCPTools = func(ctx context.Context, opts utility.FetchOptions) ([]utility.Tool, error) {
		mu.Lock()
		calls++
		lastTimeout = opts.Timeout
		mu.Unlock()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if strings.Contains(opts.URL, "fail") {
			return nil, errors.New("secret endpoint response")
		}
		return []utility.Tool{{Name: "search", Description: "Search", InputSchema: map[string]any{"type": "object"}}}, nil
	}
	count := func() int {
		var n int
		if err := read.QueryRow("SELECT count(*) FROM t_ai_mcp_server").Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	req := MCPDiscoveryRequest{URL: "https://example.com/mcp", ServerType: "streamable-http", Headers: map[string]string{"Authorization": "secret"}}
	before := count()
	mu.Lock()
	beforeInvalidCalls := calls
	mu.Unlock()
	invalidResults, invalidCode, invalidErr := s.ImportMCPServers(t.Context(), "s-owner", ImportMCPRequest{Servers: map[string]json.RawMessage{"null-header": json.RawMessage(`{"type":"sse","url":"https://example.com","headers":{"Authorization":null}}`)}})
	mu.Lock()
	afterInvalidCalls := calls
	mu.Unlock()
	if invalidErr != nil || invalidCode != common.CodeSuccess || len(invalidResults) != 1 || invalidResults[0].Success || count() != before || afterInvalidCalls != beforeInvalidCalls {
		t.Fatal("null header reached remote or SQL", invalidResults, invalidCode, invalidErr)
	}
	if _, code, err := s.TestMCPServer(t.Context(), "s-owner", req); err != nil || code != common.CodeSuccess || count() != before {
		t.Fatal("preview mutated database", code, err)
	}
	for _, id := range []string{"s-member", "s-inactive", "missing"} {
		mu.Lock()
		beforeCalls := calls
		mu.Unlock()
		if _, code, err := s.TestMCPServer(t.Context(), id, req); err == nil || code != common.CodeForbidden {
			t.Fatal("unauthorized preview", id, code)
		}
		mu.Lock()
		if calls != beforeCalls {
			t.Fatal("denied preview reached remote")
		}
		mu.Unlock()
	}
	imported := ImportMCPRequest{Servers: map[string]json.RawMessage{"good": json.RawMessage(`{"type":"sse","url":"https://example.com","authorization_token":"secret","tool_configuration":{"custom":true},"zero":0}`), "bad": json.RawMessage(`{"type":"sse","url":"https://fail.example.com"}`)}}
	results, code, err := s.ImportMCPServers(t.Context(), "s-owner", imported)
	if err != nil || code != common.CodeSuccess || len(results) != 2 || count() != before+1 {
		t.Fatal("per-entry atomic import", results, code, err)
	}
	if results[0].Success || strings.Contains(results[0].Message, "secret") || !results[1].Success {
		t.Fatal("failure semantics", results)
	}
	id := results[1].ID
	var template, token string
	if err := read.QueryRow("SELECT headers->>'Authorization',variables->>'authorization_token' FROM t_ai_mcp_server WHERE id=$1", id).Scan(&template, &token); err != nil || template != "Bearer ${authorization_token}" || token != "secret" {
		t.Fatal("MCP auth import did not persist template and variable separately", err)
	}
	if _, code, err := s.GetMCPServerTools(t.Context(), "s-other", id, 0); err == nil || code != common.CodeForbidden {
		t.Fatal("foreign discovery permitted")
	}
	if _, err := read.Exec("UPDATE t_ai_mcp_server SET variables=jsonb_set(variables,'{tools,search,enabled}','false'::jsonb) WHERE id=$1", id); err != nil {
		t.Fatal(err)
	}
	if tools, code, err := s.GetMCPServerTools(t.Context(), "s-owner", id, 2.5); err != nil || code != common.CodeSuccess || len(tools) != 1 || tools[0]["enabled"] != false {
		t.Fatal("owned discovery or disabled tool state failed", code, err)
	}

	mu.Lock()
	if lastTimeout != 2500*time.Millisecond {
		t.Fatal("GET tools timeout ignored")
	}
	mu.Unlock()
	// Simultaneous imports share the tenant lock and choose distinct names.
	var wg sync.WaitGroup
	errs := make(chan error, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			r, _, e := s.ImportMCPServers(t.Context(), "s-owner", ImportMCPRequest{Servers: map[string]json.RawMessage{"good": imported.Servers["good"]}})
			if e != nil || len(r) != 1 || !r[0].Success {
				errs <- errors.New("concurrent import failed")
			}
		}()
	}
	wg.Wait()
	close(errs)
	for e := range errs {
		t.Error(e)
	}
	var names string
	if err := read.QueryRow("SELECT string_agg(name,',' ORDER BY name) FROM t_ai_mcp_server WHERE tenant_id='s-owner'").Scan(&names); err != nil || names != "good,good_0,good_1" {
		t.Fatal("name collision serialization", names, err)
	}
	// Commit failure must roll back all columns in that entry.
	if _, err := read.Exec("CREATE FUNCTION fail_mcp_insert() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'forced'; END $$; CREATE TRIGGER fail_mcp BEFORE INSERT ON t_ai_mcp_server FOR EACH ROW EXECUTE FUNCTION fail_mcp_insert()"); err != nil {
		t.Fatal(err)
	}
	before = count()
	r, _, err := s.ImportMCPServers(t.Context(), "s-owner", ImportMCPRequest{Servers: map[string]json.RawMessage{"rollback": imported.Servers["good"]}})
	if err != nil || len(r) != 1 || r[0].Success || count() != before {
		t.Fatal("failed insert left data", r, err)
	}
	if _, err := read.Exec("DROP TRIGGER fail_mcp ON t_ai_mcp_server; DROP FUNCTION fail_mcp_insert()"); err != nil {
		t.Fatal(err)
	}
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	if _, _, err := s.ImportMCPServers(cancelled, "s-owner", imported); err == nil || count() != before {
		t.Fatal("cancelled import mutated database")
	}
	originalFetch := s.fetchMCPTools
	two := ImportMCPRequest{Servers: map[string]json.RawMessage{"a": imported.Servers["good"], "b": imported.Servers["good"]}}
	inFlight, cancelInFlight := context.WithCancel(t.Context())
	defer cancelInFlight()
	scheduled := 0
	s.fetchMCPTools = func(ctx context.Context, opts utility.FetchOptions) ([]utility.Tool, error) {
		scheduled++
		cancelInFlight()
		return nil, ctx.Err()
	}
	if _, code, err := s.ImportMCPServers(inFlight, "s-owner", two); err == nil || code == common.CodeSuccess || scheduled != 1 || count() != before {
		t.Fatal("cancellation scheduled subsequent entry", code, err, scheduled)
	}
	scheduled = 0
	s.fetchMCPTools = func(ctx context.Context, opts utility.FetchOptions) ([]utility.Tool, error) {
		scheduled++
		if err := db.Model(&entity.UserTenant{}).Where("id = ?", "s-owner").Update("role", "normal").Error; err != nil {
			return nil, err
		}
		return []utility.Tool{{Name: "search", InputSchema: map[string]any{"type": "object"}}}, nil
	}
	if _, code, err := s.ImportMCPServers(t.Context(), "s-owner", two); err == nil || code != common.CodeForbidden || scheduled != 1 || count() != before {
		t.Fatal("revocation scheduled or persisted entry", code, err, scheduled)
	}
	if err := db.Model(&entity.UserTenant{}).Where("id = ?", "s-owner").Update("role", "owner").Error; err != nil {
		t.Fatal(err)
	}
	s.fetchMCPTools = originalFetch
	t.Run("discover before write", func(t *testing.T) {
		testMCPDiscoverBeforeWrite(t, read)
	})
	t.Log("preview read-only; inactive/member/foreign denial; per-entry failure atomicity; serialized duplicate rename; disabled tools and arbitrary JSON variables; rollback and cancellation/revocation independently read back")
}

func TestMCPImportAuthorizationToken(t *testing.T) {
	for _, tc := range []struct {
		config string
		want   MCPHeaders
	}{
		{`"authorization_token":"token"`, MCPHeaders{"Authorization": "Bearer ${authorization_token}"}},
		{`"authorization_token":"token","headers":{"authorization":"Basic abc"}`, MCPHeaders{"authorization": "Basic abc"}},
		{`"authorization_token":"token","headers":{"X-Key":"${authorization_token}"}`, MCPHeaders{"X-Key": "${authorization_token}"}},
		{`"authorization_token":"token","headers":{}`, MCPHeaders{}},
		{`"authorization_token":"   "`, MCPHeaders{}},
	} {
		raw := json.RawMessage(`{"type":"sse","url":"https://example.invalid",` + tc.config + "}")
		req, vars, err := decodeMCPImport("test", raw, 10)
		if err != nil || !maps.Equal(req.Headers, tc.want) || req.Variables["authorization_token"] != vars["authorization_token"] || vars["authorization_token"] == nil {
			t.Fatalf("incorrect import: %v %v", err, req.Headers)
		}
	}
}

func testMCPDiscoverBeforeWrite(t *testing.T, read *sql.DB) {
	const owner = "s-owner"
	var calls int
	var options utility.FetchOptions
	fetch := func(ctx context.Context, opts utility.FetchOptions) ([]utility.Tool, error) {
		calls++
		options = opts
		if strings.Contains(opts.URL, "fail") {
			return nil, errors.New("secret error")
		}
		return []utility.Tool{{Name: "search", Description: "live"}}, nil
	}
	svc := NewMCPServiceWithDiscovery(fetch)
	req := CreateMCPServerRequest{Name: "created", URL: "https://example.invalid/mcp", ServerType: "sse", Headers: json.RawMessage(`{"Authorization":"Bearer ${key}"}`), Variables: json.RawMessage(`{"key":"abc","tools":{"injected":{}}}`)}
	if _, code, err := svc.CreateMCPServer(t.Context(), "s-member", req); err == nil || code != common.CodeForbidden || calls != 0 {
		t.Fatal("unauthorized create reached discovery")
	}
	req.Timeout = 61
	if _, _, err := svc.CreateMCPServer(t.Context(), owner, req); err == nil || calls != 0 {
		t.Fatal("invalid timeout reached discovery")
	}
	req.Timeout = 0
	fail := req
	fail.URL = "https://example.invalid/fail"
	if _, code, err := svc.CreateMCPServer(t.Context(), owner, fail); err == nil || code != common.CodeDataError || strings.Contains(err.Error(), "secret") {
		t.Fatal("failed discovery accepted or leaked")
	}
	created, code, err := svc.CreateMCPServer(t.Context(), owner, req)
	if err != nil || code != common.CodeSuccess || calls != 2 || options.Timeout != 10*time.Second || options.Headers["Authorization"] != "Bearer ${key}" || options.Variables["key"] != "abc" {
		t.Fatal("create discovery contract", code, err)
	}
	if _, _, err := svc.CreateMCPServer(t.Context(), owner, req); !errors.Is(err, ErrMCPDuplicateName) || calls != 2 {
		t.Fatal("known duplicate reached remote", err)
	}
	snapshot := func() string {
		var raw string
		if err := read.QueryRow("SELECT to_jsonb(m)::text FROM t_ai_mcp_server m WHERE id=$1", created.ID).Scan(&raw); err != nil {
			t.Fatal(err)
		}
		return raw
	}
	if raw := snapshot(); !strings.Contains(raw, "live") || strings.Contains(raw, "injected") {
		t.Fatal("tool cache did not come from discovery")
	}
	if _, err := read.Exec("UPDATE t_ai_mcp_server SET variables=jsonb_set(variables,'{tools,search,enabled}','false'::jsonb) WHERE id=$1", created.ID); err != nil {
		t.Fatal(err)
	}
	renamed := "renamed"
	if _, _, err := svc.UpdateMCPServer(t.Context(), owner, created.ID, UpdateMCPServerRequest{Name: &renamed}); err != nil || calls != 2 || !strings.Contains(snapshot(), "live") {
		t.Fatal("rename touched discovery or lost tools", err)
	}
	before := snapshot()
	foreign := "https://other.invalid/mcp"
	for _, edit := range []UpdateMCPServerRequest{{URL: &foreign}, {Timeout: json.RawMessage(`"NaN"`)}, {Timeout: json.RawMessage(`61`)}, {Timeout: json.RawMessage(`"invalid"`)}} {
		if _, _, err := svc.UpdateMCPServer(t.Context(), owner, created.ID, edit); err == nil || calls != 2 || snapshot() != before {
			t.Fatal("unsafe edit reached remote or changed state")
		}
	}
	if _, _, err = svc.UpdateMCPServer(t.Context(), owner, created.ID, UpdateMCPServerRequest{URL: &fail.URL}); err == nil || snapshot() != before {
		t.Fatal("failed refresh mutated row")
	}
	if _, _, err = svc.UpdateMCPServer(t.Context(), owner, created.ID, UpdateMCPServerRequest{Variables: json.RawMessage(`{"key":"rotated","tools":{"forged":{}}}`), Timeout: json.RawMessage(`"1.25"`)}); err != nil || calls != 4 || options.Timeout != 1250*time.Millisecond || options.Variables["key"] != "rotated" || options.Headers["Authorization"] != "Bearer ${key}" {
		t.Fatal("edit did not merge connection settings", err)
	}
	if raw := snapshot(); strings.Contains(raw, "forged") || !strings.Contains(raw, "rotated") || !strings.Contains(raw, `"enabled": false`) {
		t.Fatal("refresh replaced disabled tool or trusted supplied cache")
	}
	// A concurrent connection change must survive the slower network response.
	svc.fetchMCPTools = func(ctx context.Context, opts utility.FetchOptions) ([]utility.Tool, error) {
		if _, err := read.Exec("UPDATE t_ai_mcp_server SET url='https://example.invalid/concurrent' WHERE id=$1", created.ID); err != nil {
			return nil, err
		}
		return []utility.Tool{{Name: "stale"}}, nil
	}
	if _, _, err = svc.UpdateMCPServer(t.Context(), owner, created.ID, UpdateMCPServerRequest{URL: &req.URL}); !errors.Is(err, errMCPConnectionChanged) || !strings.Contains(snapshot(), "concurrent") || strings.Contains(snapshot(), "stale") {
		t.Fatal("stale discovery overwrote newer settings", err)
	}
}
