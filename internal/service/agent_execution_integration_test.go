//go:build integration

package service

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/redis/go-redis/v9"
	"github.com/spf13/viper"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/agent/component"
	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/service/nlp"
	"multirag/internal/storage"
	"multirag/internal/testsupport"
	"multirag/internal/tokenizer"
)

// SQL diagnostics retain only the server's SQLSTATE and primary message. The
// query callback is deliberately never called, so SQL parameters, DSNs and
// configured credentials cannot be serialized into case evidence.
type agentSQLDiagnosticLogger struct {
	logger.Interface
	journal *testsupport.CaseJournal
}

func (l *agentSQLDiagnosticLogger) Trace(_ context.Context, _ time.Time, _ func() (string, int64), err error) {
	if err == nil || errors.Is(err, gorm.ErrRecordNotFound) {
		return
	}
	fields := map[string]any{"error_type": fmt.Sprintf("%T", err)}
	var pgError *pgconn.PgError
	if errors.As(err, &pgError) {
		fields["sqlstate"] = pgError.Code
		fields["message"] = pgError.Message
	}
	l.journal.Event("agent-sql-operation-error", fields)
}

// This fixture owns one fresh PostgreSQL database and explicitly reserved Redis
// keys. It neither migrates a business database nor flushes shared Redis state.
type agentExecutionFixture struct {
	db                                      *gorm.DB
	read                                    *sql.DB
	redis                                   *redis.Client
	redisRead                               *redis.Client
	journal                                 *testsupport.CaseJournal
	owner, team, invited, revoked, disabled string
	keys                                    []string
	modelCalls                              atomic.Int32
}

// Tool message IDs are generated inside the run. Reserve the exact keys
// before the Redis transaction and independently verify cleanup.
type agentLogJournal struct {
	sync.Mutex
	f    *agentExecutionFixture
	keys map[string]bool
}

func (j *agentLogJournal) DialHook(next redis.DialHook) redis.DialHook          { return next }
func (j *agentLogJournal) ProcessHook(next redis.ProcessHook) redis.ProcessHook { return next }
func (j *agentLogJournal) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		if err := j.reserveLogKeys(ctx, cmds); err != nil {
			return err
		}
		// A fresh connection may run its own initialization pipeline via
		// this hook. Never hold the journal mutex across that round trip.
		return next(ctx, cmds)
	}
}

func (j *agentLogJournal) reserveLogKeys(ctx context.Context, cmds []redis.Cmder) error {
	j.Lock()
	defer j.Unlock()
	for _, cmd := range cmds {
		if cmd.Name() != "set" {
			continue
		}
		key, _ := cmd.Args()[1].(string)
		if j.keys[key] || (!strings.HasPrefix(key, "agent-log-task:") && !strings.HasSuffix(key, "-logs")) {
			continue
		}
		j.f.journal.Event("reserve-tool-log", map[string]any{"key": key})
		if count, err := j.f.redisRead.Exists(ctx, key).Result(); err != nil || count != 0 {
			return errors.New("agent tool log key already occupied")
		}
		j.keys[key] = true
	}
	return nil
}

func newAgentExecutionFixture(t *testing.T) *agentExecutionFixture {
	t.Helper()
	if os.Getenv("REQUIRE_SERVICES") != "1" {
		t.Fatal("selected agent integration tests require REQUIRE_SERVICES=1")
	}
	j := testsupport.NewCase(t)
	base := filepath.Join("..", "..", "configs", "service_conf.yaml")
	overlay := os.Getenv("MULTIRAG_AGENT_EXECUTION_CONFIG")
	if overlay == "" {
		t.Fatal("MULTIRAG_AGENT_EXECUTION_CONFIG must name the read-only local overlay")
	}
	cfg := viper.New()
	cfg.SetConfigFile(base)
	if cfg.ReadInConfig() != nil {
		t.Fatal("tracked agent test config unavailable")
	}
	cfg.SetConfigFile(overlay)
	if cfg.MergeInConfig() != nil {
		t.Fatal("read-only local service overlay required")
	}
	pgHost := cfg.GetString("postgresql.host")
	pgPort := cfg.GetInt("postgresql.port")
	redisHost := cfg.GetString("redis.host")
	redisPort := cfg.GetInt("redis.port")
	if host, port, err := net.SplitHostPort(redisHost); err == nil {
		redisHost = host
		var parsed int
		if _, err := fmt.Sscan(port, &parsed); err != nil {
			t.Fatal("invalid Redis port")
		}
		redisPort = parsed
	}
	if redisPort == 0 {
		redisPort = 6379
	}
	if net.ParseIP(pgHost) == nil || !net.ParseIP(pgHost).IsLoopback() || net.ParseIP(redisHost) == nil || !net.ParseIP(redisHost).IsLoopback() || pgPort < 1 || pgPort > 65535 || redisPort < 1 || redisPort > 65535 {
		t.Fatal("loopback PostgreSQL and Redis are required")
	}
	dbCfg := serverconfig.DatabaseConfig{Driver: "postgres", Host: pgHost, Port: pgPort, Username: cfg.GetString("postgresql.user"), Password: cfg.GetString("postgresql.password"), Database: "postgres", Schema: "public"}
	if dbCfg.Username == "" {
		t.Fatal("PostgreSQL role required")
	}
	name := "multirag_after22_a_agent_" + agentTestID()
	tables := []string{"usr_ai.t_ai_users", "usr_ai.t_ai_tenants", "usr_ai.t_ai_user_tenants", "usr_ai.t_ai_user_canvases", "usr_ai.t_ai_user_canvas_version"}
	j.Event("reserve-agent-scratch-before-create", map[string]any{"database": name, "schema": "usr_ai", "tables": tables, "postgres_endpoint": net.JoinHostPort(pgHost, fmt.Sprint(pgPort)), "redis_endpoint": net.JoinHostPort(redisHost, fmt.Sprint(redisPort)), "redis_db": cfg.GetInt("redis.db"), "config_files": []string{base, overlay}})
	dsn, err := dao.PostgresDSN(dbCfg)
	if err != nil {
		t.Fatal("admin DSN configuration invalid")
	}
	admin, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("PostgreSQL admin connection unavailable")
	}
	t.Cleanup(func() { _ = admin.Close() })
	ready, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	if admin.PingContext(ready) != nil {
		t.Fatal("required PostgreSQL unavailable")
	}
	var exists bool
	if err := admin.QueryRowContext(ready, "SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname=$1)", name).Scan(&exists); err != nil || exists {
		t.Fatal("scratch database must be absent")
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_, dropErr := admin.ExecContext(ctx, `DROP DATABASE IF EXISTS "`+name+`" WITH (FORCE)`)
		var present bool
		readErr := admin.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname=$1)", name).Scan(&present)
		j.Event("agent-scratch-cleanup-readback", map[string]any{"database": name, "schema": "usr_ai", "tables": tables, "absent": dropErr == nil && readErr == nil && !present})
		if dropErr != nil || readErr != nil || present {
			t.Error("independent agent scratch cleanup failed")
		}
	})
	if _, err := admin.ExecContext(ready, `CREATE DATABASE "`+name+`"`); err != nil {
		t.Fatal("create owned scratch database failed")
	}
	dbCfg.Database = name
	dbCfg.Schema = "usr_ai"
	dsn, err = dao.PostgresDSN(dbCfg)
	if err != nil {
		t.Fatal("scratch DSN invalid")
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: &agentSQLDiagnosticLogger{Interface: logger.Default.LogMode(logger.Silent), journal: j}})
	if err != nil {
		t.Fatal("owned PostgreSQL connection unavailable")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = pool.Close() })
	read, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("independent PostgreSQL reader unavailable")
	}
	t.Cleanup(func() { _ = read.Close() })
	f := &agentExecutionFixture{db: db, read: read, journal: j, owner: agentTestID(), team: agentTestID(), invited: agentTestID(), revoked: agentTestID(), disabled: agentTestID()}
	f.exec(t, `CREATE SCHEMA usr_ai;
 CREATE TABLE usr_ai.t_ai_users(id varchar(32) PRIMARY KEY,nickname text,email text,status varchar(1),is_active boolean NOT NULL);
 CREATE TABLE usr_ai.t_ai_tenants(id varchar(32) PRIMARY KEY,status varchar(1));
 CREATE TABLE usr_ai.t_ai_user_tenants(id varchar(32) PRIMARY KEY,user_id varchar(32),tenant_id varchar(32),role text,status varchar(1));
 CREATE TABLE usr_ai.t_ai_user_canvases(id varchar(32) PRIMARY KEY,avatar text,user_id varchar(255) NOT NULL,tags varchar(512) NOT NULL DEFAULT '',title varchar(255),permission varchar(16) NOT NULL DEFAULT 'me',release boolean NOT NULL DEFAULT false,description text,canvas_type varchar(32),canvas_category varchar(32) NOT NULL DEFAULT 'agent_canvas',dsl jsonb,create_time bigint,create_date timestamptz,update_time bigint,update_date timestamptz);
 CREATE TABLE usr_ai.t_ai_user_canvas_version(id varchar(32) PRIMARY KEY,release boolean NOT NULL DEFAULT false,user_canvas_id varchar(255) NOT NULL,title varchar(255),description text,dsl jsonb,create_time bigint,create_date timestamptz,update_time bigint,update_date timestamptz);`)
	for _, id := range []string{f.owner, f.team, f.invited, f.revoked, f.disabled} {
		j.Event("reserve-agent-identity-rows", map[string]any{"database": name, "actor_id": id, "tenant_id": id, "tables": tables[:2]})
		if _, err := read.Exec("INSERT INTO t_ai_users(id,nickname,email,status,is_active) VALUES($1,'agent-test','agent-test@example.invalid','1',$2)", id, id != f.disabled); err != nil {
			t.Fatal(err)
		}
		if _, err := read.Exec("INSERT INTO t_ai_tenants(id,status) VALUES($1,'1')", id); err != nil {
			t.Fatal(err)
		}
	}
	for _, membership := range []struct{ actor, role, status string }{{f.team, "normal", "1"}, {f.invited, "invite", "1"}, {f.revoked, "normal", "0"}, {f.disabled, "normal", "1"}} {
		id := agentTestID()
		j.Event("reserve-agent-membership", map[string]any{"id": id, "user_id": membership.actor, "tenant_id": f.owner, "role": membership.role, "status": membership.status})
		if _, err := read.Exec("INSERT INTO t_ai_user_tenants(id,user_id,tenant_id,role,status) VALUES($1,$2,$3,$4,$5)", id, membership.actor, f.owner, membership.role, membership.status); err != nil {
			t.Fatal(err)
		}
	}
	f.exec(t, `CREATE TABLE usr_ai.t_ai_tasks(id varchar(32) PRIMARY KEY,doc_id varchar(32))`)
	options := &redis.Options{Addr: net.JoinHostPort(redisHost, fmt.Sprint(redisPort)), Password: cfg.GetString("redis.password"), DB: cfg.GetInt("redis.db")}
	f.redis = redis.NewClient(options)
	f.redisRead = redis.NewClient(options)
	logs := &agentLogJournal{f: f, keys: map[string]bool{}}
	f.redis.AddHook(logs)
	t.Cleanup(func() { _ = f.redis.Close(); _ = f.redisRead.Close() })
	if f.redis.Ping(ready).Err() != nil {
		t.Fatal("required Redis unavailable")
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		var cleanupErr, errorRead error
		var remaining int64
		logs.Lock()
		for key := range logs.keys {
			f.keys = append(f.keys, key)
		}
		logs.Unlock()
		if len(f.keys) > 0 {
			cleanupErr = f.redis.Del(ctx, f.keys...).Err()
			remaining, errorRead = f.redisRead.Exists(ctx, f.keys...).Result()
		}
		j.Event("agent-redis-cleanup-readback", map[string]any{"keys": f.keys, "remaining": remaining, "confirmed": cleanupErr == nil && errorRead == nil && remaining == 0})
		if cleanupErr != nil || errorRead != nil || remaining != 0 {
			t.Error("independent exact Redis cleanup failed")
		}
	})
	previous := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = previous })
	return f
}

func agentTestID() string                  { return strings.ReplaceAll(uuid.NewString(), "-", "") }
func agentTestString(value string) *string { return &value }
func (f *agentExecutionFixture) exec(t *testing.T, query string, args ...any) {
	t.Helper()
	if err := f.db.Exec(query, args...).Error; err != nil {
		t.Fatal(err)
	}
}
func (f *agentExecutionFixture) service() *AgentService {
	s := NewAgentService()
	s.runClient = func() (*redis.Client, error) { return f.redis, nil }
	s.modelResolver = func(_ context.Context, _ *gorm.DB, tenant, id string) (model.ToolCallingChatModel, error) {
		f.modelCalls.Add(1)
		if tenant != f.team || id != "9007199254740993" {
			return nil, fmt.Errorf("unexpected authorized model identity")
		}
		return &agentIntegrationModel{}, nil
	}
	return s
}
func (f *agentExecutionFixture) create(t *testing.T, s *AgentService, actor string, dsl json.RawMessage, permission string) *entity.UserCanvas {
	t.Helper()
	f.journal.Event("reserve-agent-create-in-owned-table", map[string]any{"actor_id": actor, "table": "usr_ai.t_ai_user_canvases"})
	row, code, err := s.CreateAgent(t.Context(), actor, &SaveAgentRequest{Title: agentTestString("created-" + agentTestID()[:8]), Permission: agentTestString(permission), DSL: dsl})
	if err != nil || code != common.CodeSuccess || row == nil {
		t.Fatalf("CreateAgent: %v %v", code, err)
	}
	return row
}
func (f *agentExecutionFixture) reserveRun(t *testing.T, s *AgentService) string {
	t.Helper()
	id := agentTestID()
	keys := []string{agentRecordKey(id), agentRecordKey(id) + ":lock", agentRecordKey(id) + ":cancel", "agent:cp:" + id}
	f.journal.Event("reserve-exact-agent-run-before-execution", map[string]any{"run_id": id, "keys": keys})
	if count, err := f.redisRead.Exists(t.Context(), keys...).Result(); err != nil || count != 0 {
		t.Fatal("owned run key precondition failed")
	}
	f.keys = append(f.keys, keys...)
	s.runID = func() string { return id }
	return id
}
func (f *agentExecutionFixture) run(t *testing.T, s *AgentService, actor, canvasID string, req *AgentRunRequest) []AgentRunEvent {
	t.Helper()
	return f.runWithContext(t, t.Context(), s, actor, canvasID, req)
}
func (f *agentExecutionFixture) runWithContext(t *testing.T, parent context.Context, s *AgentService, actor, canvasID string, req *AgentRunRequest) []AgentRunEvent {
	t.Helper()
	ctx, cancel := context.WithTimeout(parent, 5*time.Second)
	defer cancel()
	events, code, err := s.RunAgent(ctx, actor, canvasID, req)
	if err != nil || code != common.CodeSuccess || events == nil {
		t.Fatalf("RunAgent: %v %v", code, err)
	}
	ensureAgentIntegrationRunCleanup(t, cancel, events, nil)
	var result []AgentRunEvent
	for {
		select {
		case event, ok := <-events:
			if !ok {
				return result
			}
			result = append(result, event)
		case <-ctx.Done():
			t.Fatal("agent execution did not close within bound")
			return nil
		}
	}
}
func (f *agentExecutionFixture) record(t *testing.T, id string) *agentExecutionRecord {
	t.Helper()
	raw, err := f.redisRead.Get(t.Context(), agentRecordKey(id)).Bytes()
	if err != nil {
		t.Fatal(err)
	}
	var record agentExecutionRecord
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if err := decoder.Decode(&record); err != nil {
		t.Fatal(err)
	}
	return &record
}
func agentEvent(t *testing.T, events []AgentRunEvent, name string) AgentRunEvent {
	t.Helper()
	for _, event := range events {
		if event.Event == name {
			return event
		}
	}
	t.Fatalf("missing %s in %v", name, events)
	return AgentRunEvent{}
}
func assertAgentSuccess(t *testing.T, code common.ErrorCode, err error) {
	t.Helper()
	if code != common.CodeSuccess || err != nil {
		t.Fatalf("operation failed: %v %v", code, err)
	}
}
func assertAgentDenied(t *testing.T, code common.ErrorCode, err error) {
	t.Helper()
	if code == common.CodeSuccess || err == nil {
		t.Fatalf("operation unexpectedly succeeded: %v %v", code, err)
	}
}
func (f *agentExecutionFixture) versionCount(t *testing.T, id string) int {
	t.Helper()
	var count int
	if err := f.read.QueryRow("SELECT count(*) FROM t_ai_user_canvas_version WHERE user_canvas_id=$1", id).Scan(&count); err != nil {
		t.Fatal(err)
	}
	return count
}
func (f *agentExecutionFixture) canvasRelease(t *testing.T, id string) bool {
	t.Helper()
	var release bool
	if err := f.read.QueryRow("SELECT release FROM t_ai_user_canvases WHERE id=$1", id).Scan(&release); err != nil {
		t.Fatal(err)
	}
	return release
}
func agentMessageDSL(text string) json.RawMessage {
	raw, _ := json.Marshal(map[string]any{"version": 1, "components": map[string]any{"begin": map[string]any{"obj": map[string]any{"component_name": "Begin", "params": map[string]any{}}, "upstream": []string{}, "downstream": []string{"message"}}, "message": map[string]any{"obj": map[string]any{"component_name": "Message", "params": map[string]any{"text": text}}, "upstream": []string{"begin"}, "downstream": []string{}}}, "globals": map[string]any{"exact_id": json.Number("9007199254740993")}})
	return raw
}
func agentWaitingDSL() json.RawMessage {
	return json.RawMessage(`{"version":1,"components":{"begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["wait"]},"wait":{"obj":{"component_name":"UserFillUp","params":{"tips":"Please reply"}},"upstream":["begin"],"downstream":["message"]},"message":{"obj":{"component_name":"Message","params":{"text":"original {{sys.query}} / {{wait@user_input}}"}},"upstream":["wait"],"downstream":[]}},"globals":{"exact_id":9007199254740993}}`)
}

type agentIntegrationModel struct{}

func (*agentIntegrationModel) Generate(ctx context.Context, _ []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	tokenizer.RecordRunTokenUsage(ctx, 7, 10, 17)
	return &schema.Message{Role: schema.Assistant, Content: "controlled model output"}, nil
}
func (m *agentIntegrationModel) Stream(ctx context.Context, messages []*schema.Message, opts ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	message, err := m.Generate(ctx, messages, opts...)
	if err != nil {
		return nil, err
	}
	return schema.StreamReaderFromArray([]*schema.Message{message}), nil
}
func (m *agentIntegrationModel) WithTools([]*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	return m, nil
}

func TestAgentExecutionIntegrationOwnerSettings(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	row := f.create(t, s, f.owner, agentMessageDSL("original"), "team")
	_, code, err := s.PublishAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	_, code, err = s.GetAgent(t.Context(), f.team, row.ID)
	assertAgentSuccess(t, code, err)
	type state struct {
		owner, permission, title, avatar, dsl string
		versions                              int
		released                              bool
	}
	read := func() state {
		t.Helper()
		var snapshot state
		err := f.read.QueryRow("SELECT user_id, permission, title, COALESCE(avatar, ''), dsl::text FROM t_ai_user_canvases WHERE id=$1", row.ID).
			Scan(&snapshot.owner, &snapshot.permission, &snapshot.title, &snapshot.avatar, &snapshot.dsl)
		if err != nil {
			t.Fatal(err)
		}
		snapshot.versions = f.versionCount(t, row.ID)
		snapshot.released = f.canvasRelease(t, row.ID)
		return snapshot
	}
	expected := read()
	if expected.owner != f.owner || expected.permission != "team" || expected.versions != 1 || !expected.released {
		t.Fatal("expected a published shared agent")
	}
	settings := &SaveAgentRequest{Permission: agentTestString("me"), Title: agentTestString("Private"), Avatar: agentTestString("new")}
	for _, actor := range []string{f.team, f.invited, f.revoked, agentTestID()} {
		for _, request := range []*SaveAgentRequest{
			{Permission: agentTestString("me")},
			{Permission: agentTestString("team")},
			settings,
			{Title: agentTestString("Renamed")},
			{DSL: agentMessageDSL("modified")},
		} {
			_, code, err := s.UpdateAgent(t.Context(), actor, row.ID, request)
			assertAgentDenied(t, code, err)
			if read() != expected {
				t.Fatal("denied update changed canvas or versions")
			}
		}
	}
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{Permission: agentTestString("team")})
	assertAgentSuccess(t, code, err)
	if read() != expected {
		t.Fatal("permission round trip changed existing settings")
	}
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, settings)
	assertAgentSuccess(t, code, err)
	expected.permission, expected.title, expected.avatar = "me", "Private", "new"
	if read() != expected {
		t.Fatal("owner settings did not persist or affected unrelated fields")
	}
	_, code, err = s.GetAgent(t.Context(), f.team, row.ID)
	assertAgentDenied(t, code, err)
}

func TestAgentExecutionIntegrationCRUDAndAuthorization(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	row := f.create(t, s, f.owner, agentMessageDSL("hello"), "team")
	for _, actor := range []string{f.owner, f.team} {
		if _, code, err := s.GetAgent(t.Context(), actor, row.ID); err != nil || code != common.CodeSuccess {
			t.Fatalf("read denied for accepted actor: %v %v", code, err)
		}
	}
	for _, actor := range []string{f.invited, f.revoked, f.disabled} {
		_, code, err := s.GetAgent(t.Context(), actor, row.ID)
		assertAgentDenied(t, code, err)
	}
	deniedTitle := "not-owned"
	for _, actor := range []string{f.team, f.invited, f.revoked, f.disabled} {
		_, code, err := s.UpdateAgent(t.Context(), actor, row.ID, &SaveAgentRequest{Title: &deniedTitle})
		assertAgentDenied(t, code, err)
		_, code, err = s.PublishAgent(t.Context(), actor, row.ID)
		assertAgentDenied(t, code, err)
		code, err = s.DeleteAgent(t.Context(), actor, row.ID)
		assertAgentDenied(t, code, err)
	}
	_, code, err := s.CreateAgent(t.Context(), f.disabled, &SaveAgentRequest{Title: agentTestString("disabled-create"), DSL: agentMessageDSL("unavailable")})
	assertAgentDenied(t, code, err)
	var disabledCanvases int
	if err := f.read.QueryRow("SELECT count(*) FROM t_ai_user_canvases WHERE user_id=$1", f.disabled).Scan(&disabledCanvases); err != nil || disabledCanvases != 0 {
		t.Fatal("disabled owner created an agent")
	}

	title := "updated"
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{Title: &title})
	assertAgentSuccess(t, code, err)
	var storedTitle string
	if err := f.read.QueryRow("SELECT title FROM t_ai_user_canvases WHERE id=$1", row.ID).Scan(&storedTitle); err != nil || storedTitle != title {
		t.Fatalf("update readback=%q %v", storedTitle, err)
	}
	version, code, err := s.PublishAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	if version == nil || f.versionCount(t, row.ID) != 1 || !f.canvasRelease(t, row.ID) {
		t.Fatal("published version was not committed")
	}
	var original, current, avatar, description, category string
	if err := f.read.QueryRow("SELECT dsl::text FROM t_ai_user_canvases WHERE id=$1", row.ID).Scan(&original); err != nil {
		t.Fatal(err)
	}
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{Description: agentTestString("settings only"), Avatar: agentTestString("avatar"), CanvasCategory: agentTestString("agent_canvas")})
	assertAgentSuccess(t, code, err)
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{DSL: json.RawMessage("[]"), Description: agentTestString("must not persist")})
	assertAgentDenied(t, code, err)
	if err := f.read.QueryRow("SELECT dsl::text, avatar, description, canvas_category FROM t_ai_user_canvases WHERE id=$1", row.ID).Scan(&current, &avatar, &description, &category); err != nil || current != original || avatar != "avatar" || description != "settings only" || category != "agent_canvas" || !f.canvasRelease(t, row.ID) || f.versionCount(t, row.ID) != 1 {
		t.Fatal("settings changed DSL, release, or saved versions", err)
	}
	_, code, err = s.GetVersion(t.Context(), f.team, row.ID, version.ID)
	assertAgentSuccess(t, code, err)
	for _, actor := range []string{f.team, f.invited, f.revoked, f.disabled} {
		code, err = s.DeleteVersion(t.Context(), actor, row.ID, version.ID)
		assertAgentDenied(t, code, err)
	}

	// Both SQL and API readback must retain a numeric identifier beyond float64 precision.
	var exact, kind string
	if err := f.read.QueryRow("SELECT dsl #>> '{globals,exact_id}',jsonb_typeof(dsl #> '{globals,exact_id}') FROM t_ai_user_canvas_version WHERE id=$1", version.ID).Scan(&exact, &kind); err != nil || exact != "9007199254740993" || kind != "number" {
		t.Fatalf("published numeric JSON changed: %q %q %v", exact, kind, err)
	}
	published, code, err := s.GetVersion(t.Context(), f.owner, row.ID, version.ID)
	assertAgentSuccess(t, code, err)
	raw, err := json.Marshal(published.DSL)
	if err != nil {
		t.Fatal(err)
	}
	var decoded struct {
		Globals map[string]json.Number `json:"globals"`
	}
	if err := json.Unmarshal(raw, &decoded); err != nil || decoded.Globals["exact_id"].String() != "9007199254740993" {
		t.Fatalf("API version numeric precision lost: %s %v", raw, err)
	}
	other := f.create(t, s, f.owner, agentMessageDSL("other"), "me")
	code, err = s.DeleteVersion(t.Context(), f.owner, other.ID, version.ID)
	assertAgentDenied(t, code, err)
	if f.versionCount(t, row.ID) != 1 {
		t.Fatal("cross-canvas delete altered version")
	}
	// Renaming cannot silently duplicate an owner's other agent title.
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{Title: other.Title})
	assertAgentDenied(t, code, err)
	if err := f.read.QueryRow("SELECT title FROM t_ai_user_canvases WHERE id=$1", row.ID).Scan(&storedTitle); err != nil || storedTitle != "updated" {
		t.Fatal("failed duplicate rename changed title")
	}
	secondVersion, code, err := s.PublishAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{DSL: agentMessageDSL("unpublished draft")})
	assertAgentSuccess(t, code, err)
	if f.canvasRelease(t, row.ID) {
		t.Fatal("draft edit did not clear release")
	}
	code, err = s.DeleteVersion(t.Context(), f.owner, row.ID, secondVersion.ID)
	assertAgentSuccess(t, code, err)
	if f.versionCount(t, row.ID) != 2 || f.canvasRelease(t, row.ID) {
		t.Fatal("deleting a published snapshot lost or re-released the edited draft")
	}
	code, err = s.DeleteVersion(t.Context(), f.owner, row.ID, version.ID)
	assertAgentSuccess(t, code, err)
	if f.versionCount(t, row.ID) != 1 || f.canvasRelease(t, row.ID) {
		t.Fatal("last published version removal lost the draft or left release state")
	}
	// A disabled owner/tenant never remains readable through a TEAM membership.
	f.exec(t, "UPDATE t_ai_users SET is_active=false WHERE id=?", f.owner)
	_, code, err = s.GetAgent(t.Context(), f.team, row.ID)
	assertAgentDenied(t, code, err)
	f.exec(t, "UPDATE t_ai_users SET is_active=true WHERE id=?", f.owner)
	f.exec(t, "UPDATE t_ai_tenants SET status='0' WHERE id=?", f.owner)
	_, code, err = s.GetAgent(t.Context(), f.owner, row.ID)
	assertAgentDenied(t, code, err)
	f.exec(t, "UPDATE t_ai_tenants SET status='1' WHERE id=?", f.owner)
	code, err = s.DeleteAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	var count int
	if err := f.read.QueryRow("SELECT count(*) FROM t_ai_user_canvases WHERE id=$1", row.ID).Scan(&count); err != nil || count != 0 {
		t.Fatal("delete did not commit")
	}
}

func TestAgentExecutionIntegrationTransactionRollback(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	row := f.create(t, s, f.owner, agentMessageDSL("before"), "me")
	f.journal.Event("reserve-agent-failure-trigger-before-create", map[string]any{"function": "usr_ai.agent_test_failure", "triggers": []string{"agent_block_publish", "agent_block_delete"}, "table": "usr_ai.t_ai_user_canvases", "canvas_id": row.ID})
	f.exec(t, `CREATE FUNCTION usr_ai.agent_test_failure() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'controlled agent transaction failure'; END; $$`)
	f.exec(t, `CREATE TRIGGER agent_block_publish BEFORE UPDATE ON usr_ai.t_ai_user_canvases FOR EACH ROW WHEN (NEW.release = true) EXECUTE FUNCTION usr_ai.agent_test_failure()`)
	_, code, err := s.PublishAgent(t.Context(), f.owner, row.ID)
	assertAgentDenied(t, code, err)
	if f.versionCount(t, row.ID) != 0 || f.canvasRelease(t, row.ID) {
		t.Fatal("failed publish committed snapshot or release side effect")
	}
	f.exec(t, "DROP TRIGGER agent_block_publish ON usr_ai.t_ai_user_canvases")
	version, code, err := s.PublishAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	f.exec(t, `CREATE TRIGGER agent_block_delete BEFORE DELETE ON usr_ai.t_ai_user_canvases FOR EACH ROW EXECUTE FUNCTION usr_ai.agent_test_failure()`)
	code, err = s.DeleteAgent(t.Context(), f.owner, row.ID)
	assertAgentDenied(t, code, err)
	if f.versionCount(t, row.ID) != 1 || !f.canvasRelease(t, row.ID) {
		t.Fatal("failed canvas delete did not roll back prior version deletion")
	}
	var retained string
	if err := f.read.QueryRow("SELECT id FROM t_ai_user_canvas_version WHERE id=$1", version.ID).Scan(&retained); err != nil || retained != version.ID {
		t.Fatal("version snapshot lost in rollback")
	}
	f.exec(t, "DROP TRIGGER agent_block_delete ON usr_ai.t_ai_user_canvases")
	code, err = s.DeleteAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	if f.versionCount(t, row.ID) != 0 {
		t.Fatal("successful delete left versions")
	}
}

func TestAgentExecutionIntegrationRunAndImmutableResume(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	row := f.create(t, s, f.owner, agentMessageDSL("Echo {{sys.query}}"), "team")
	runID := f.reserveRun(t, s)
	events := f.run(t, s, f.owner, row.ID, &AgentRunRequest{Query: "hello"})
	if message := agentEvent(t, events, "message"); message.RunID != runID || message.Data["content"] != "Echo hello" {
		t.Fatalf("actual terminal message=%v", message)
	}
	agentEvent(t, events, "workflow_finished")
	if f.record(t, runID).Status != "succeeded" {
		t.Fatal("success was not durably recorded")
	}
	if remaining, err := f.redisRead.Exists(t.Context(), "agent:cp:"+runID, agentRecordKey(runID)+":lock").Result(); err != nil || remaining != 0 {
		t.Fatal("completed run retained lock/checkpoint")
	}
	waiting := f.create(t, s, f.owner, agentWaitingDSL(), "team")
	waitID := f.reserveRun(t, s)
	events = f.run(t, s, f.owner, waiting.ID, &AgentRunRequest{Query: "first"})
	pause := agentEvent(t, events, "waiting_for_user")
	interruptID, ok := pause.Data["interrupt_id"].(string)
	if !ok || interruptID == "" {
		t.Fatal("native interrupt ID missing")
	}
	before := f.record(t, waitID)
	if before.Status != "waiting" || before.ActorID != f.owner || before.CanvasID != waiting.ID {
		t.Fatal("paused ownership/status changed")
	}
	if exists, err := f.redisRead.Exists(t.Context(), "agent:cp:"+waitID).Result(); err != nil || exists != 1 {
		t.Fatal("native checkpoint not persisted")
	}
	// The accepted teammate can run this agent but cannot resume someone else's run.
	channel, code, err := s.RunAgent(t.Context(), f.team, waiting.ID, &AgentRunRequest{RunID: waitID, InterruptID: interruptID, Resume: "steal"})
	assertAgentDenied(t, code, err)
	if channel != nil {
		t.Fatal("foreign actor received event stream")
	}
	channel, code, err = s.RunAgent(t.Context(), f.owner, row.ID, &AgentRunRequest{RunID: waitID, InterruptID: interruptID, Resume: "wrong canvas"})
	assertAgentDenied(t, code, err)
	if channel != nil {
		t.Fatal("foreign canvas received event stream")
	}
	channel, code, err = s.RunAgent(t.Context(), f.owner, waiting.ID, &AgentRunRequest{RunID: waitID, InterruptID: "unknown-interrupt", Resume: "wrong interrupt"})
	assertAgentDenied(t, code, err)
	if channel != nil {
		t.Fatal("invalid interrupt accepted")
	}
	_, code, err = s.UpdateAgent(t.Context(), f.owner, waiting.ID, &SaveAgentRequest{DSL: agentMessageDSL("edited draft must not run")})
	assertAgentSuccess(t, code, err)
	events = f.run(t, s, f.owner, waiting.ID, &AgentRunRequest{RunID: waitID, InterruptID: interruptID, Resume: "reply"})
	if message := agentEvent(t, events, "message"); message.Data["content"] != "original first / reply" {
		t.Fatalf("resume used changed draft or lost prior state: %v", message)
	}
	after := f.record(t, waitID)
	if after.Status != "succeeded" || !bytes.Equal(before.DSL, after.DSL) {
		t.Fatal("resume replaced immutable execution DSL")
	}
	if f.modelCalls.Load() != 0 {
		t.Fatal("model-free graph invoked model resolver")
	}
}

func TestAgentExecutionIntegrationCancelAndSecurityOrdering(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	row := f.create(t, s, f.owner, agentWaitingDSL(), "team")
	runID := f.reserveRun(t, s)
	events := f.run(t, s, f.owner, row.ID, &AgentRunRequest{Query: "wait"})
	pause := agentEvent(t, events, "waiting_for_user")
	interruptID := pause.Data["interrupt_id"].(string)
	if pause.SessionID == "" || pause.TaskID != pause.SessionID || pause.TaskID == runID {
		t.Fatal("missing independent session")
	}
	tasks := NewTaskService(f.db, f.redis)
	if err := tasks.Cancel(t.Context(), pause.TaskID, f.team); !errors.Is(err, ErrTaskForbidden) {
		t.Fatal("foreign cancel", err)
	}
	if count, err := f.redisRead.Exists(t.Context(), agentRecordKey(runID)+":cancel").Result(); err != nil || count != 0 {
		t.Fatal("foreign cancellation created side effects")
	}
	if err := NewTaskService(f.db, f.redis).Cancel(t.Context(), f.record(t, runID).SessionID, f.owner); err != nil {
		t.Fatal(err)
	}
	record := f.record(t, runID)
	if record.Status != "cancelled" || len(record.InterruptIDs) != 0 {
		t.Fatal("waiting cancellation was not final")
	}
	if count, err := f.redisRead.Exists(t.Context(), "agent:cp:"+runID).Result(); err != nil || count != 0 {
		t.Fatal("waiting cancellation retained checkpoint")
	}
	channel, code, err := s.RunAgent(t.Context(), f.owner, row.ID, &AgentRunRequest{RunID: runID, InterruptID: interruptID, Resume: "after cancel"})
	assertAgentDenied(t, code, err)
	if channel != nil {
		t.Fatal("cancelled run resumed")
	}
	reservedRun := f.reserveRun(t, s)
	channel, code, err = s.RunAgent(t.Context(), f.owner, row.ID, &AgentRunRequest{Inputs: map[string]any{"user_id": f.team}})
	if code != common.CodeArgumentError || err == nil || channel != nil {
		t.Fatalf("reserved identity input accepted: %v %v", code, err)
	}
	if count, err := f.redisRead.Exists(t.Context(), agentRecordKey(reservedRun), "agent:cp:"+reservedRun).Result(); err != nil || count != 0 {
		t.Fatal("reserved input created execution state")
	}
	var redisCalls, modelCalls atomic.Int32
	guarded := f.service()
	guarded.runClient = func() (*redis.Client, error) { redisCalls.Add(1); return nil, fmt.Errorf("must authorize SQL first") }
	guarded.modelResolver = func(context.Context, *gorm.DB, string, string) (model.ToolCallingChatModel, error) {
		modelCalls.Add(1)
		return nil, fmt.Errorf("unauthorized model call")
	}
	for _, actor := range []string{f.invited, f.revoked, f.disabled} {
		channel, code, err := guarded.RunAgent(t.Context(), actor, row.ID, &AgentRunRequest{Query: "denied"})
		assertAgentDenied(t, code, err)
		if channel != nil {
			t.Fatal("denied actor received events")
		}
	}
	if redisCalls.Load() != 0 || modelCalls.Load() != 0 {
		t.Fatal("unauthorized SQL access reached Redis or model")
	}
	// Accepted TEAM membership grants a new, actor-bound run and uses the caller's
	// tenant model identity. Only the model boundary is controlled in this test.
	modelDSL := json.RawMessage(`{"components":{"begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["llm"]},"llm":{"obj":{"component_name":"LLM","params":{"model_id":9007199254740993,"user_prompt":"{{sys.query}}"}},"upstream":["begin"],"downstream":["message"]},"message":{"obj":{"component_name":"Message","params":{"text":"{{llm@content}}"}},"upstream":["llm"],"downstream":[]}}}`)
	modelRow := f.create(t, s, f.owner, modelDSL, "team")
	modelRun := f.reserveRun(t, s)
	events = f.run(t, s, f.team, modelRow.ID, &AgentRunRequest{Query: "controlled request"})
	for _, event := range []string{"node_started", "node_finished"} {
		inputs, ok := agentEvent(t, events, event).Data["inputs"].(map[string]any)
		if !ok || len(inputs) != 1 || inputs["query"] != "controlled request" {
			t.Fatalf("unexpected %s inputs: %v", event, inputs)
		}
	}
	if message := agentEvent(t, events, "message"); message.Data["content"] != "controlled model output" {
		t.Fatalf("LLM chain did not return controlled boundary response: %v", message)
	}
	usage, ok := agentEvent(t, events, "workflow_finished").Data["usage"].(map[string]int)
	if !ok || usage["prompt_tokens"] != 7 || usage["completion_tokens"] != 10 || usage["total_tokens"] != 17 || usage["calls"] != 1 {
		t.Fatal("workflow usage mismatch", usage)
	}
	if f.modelCalls.Load() != 1 || f.record(t, modelRun).ActorID != f.team || f.record(t, modelRun).TenantID != f.owner {
		t.Fatal("model resolution or actor/owner isolation changed")
	}
}

// The hook pauses the actual finalization Eval before Redis executes it. The
// independent reader and cancel script keep working; no sleep approximates the
// otherwise narrow race between observing completion and committing run state.
type agentFinalizeBarrier struct {
	runID    string
	entered  chan struct{}
	release  chan struct{}
	gateOnce sync.Once
	openOnce sync.Once
}

func (b *agentFinalizeBarrier) DialHook(next redis.DialHook) redis.DialHook { return next }
func (b *agentFinalizeBarrier) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}
func (b *agentFinalizeBarrier) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		arguments := cmd.Args()
		scriptMatches := false
		if cmd.Name() == "eval" && len(arguments) > 1 {
			script, ok := arguments[1].(string)
			scriptMatches = ok && script == agentFinalizeScript
		}
		ownedRun := false
		for _, argument := range arguments {
			if key, ok := argument.(string); ok && key == agentRecordKey(b.runID) {
				ownedRun = true
				break
			}
		}
		gate := false
		if scriptMatches && ownedRun {
			b.gateOnce.Do(func() { gate = true; close(b.entered) })
		}
		if gate {
			select {
			case <-b.release:
			case <-ctx.Done():
				return ctx.Err()
			}
		}
		return next(ctx, cmd)
	}
}
func (b *agentFinalizeBarrier) open() { b.openOnce.Do(func() { close(b.release) }) }

func collectAgentIntegrationEvents(t *testing.T, ctx context.Context, events <-chan AgentRunEvent) []AgentRunEvent {
	t.Helper()
	var result []AgentRunEvent
	for {
		select {
		case event, ok := <-events:
			if !ok {
				return result
			}
			result = append(result, event)
		case <-ctx.Done():
			t.Fatal("barrier-controlled run did not finish")
			return nil
		}
	}
}

func assertAgentCancelledRecord(t *testing.T, f *agentExecutionFixture, runID string, events []AgentRunEvent) {
	t.Helper()
	agentEvent(t, events, "cancelled")
	for _, event := range events {
		if event.Event == "workflow_finished" {
			t.Fatal("cancelled run emitted successful completion")
		}
	}
	record := f.record(t, runID)
	if record.Status != "cancelled" || len(record.InterruptIDs) != 0 {
		t.Fatalf("cancellation lost during finalization: status=%s interrupts=%v", record.Status, record.InterruptIDs)
	}
	if remaining, err := f.redisRead.Exists(t.Context(), "agent:cp:"+runID, agentRecordKey(runID)+":lock").Result(); err != nil || remaining != 0 {
		t.Fatal("cancelled finalization retained checkpoint/lease")
	}
}

func TestAgentExecutionIntegrationCancelFinalizationRaces(t *testing.T) {
	for _, waiting := range []bool{false, true} {
		name := "running-record"
		if waiting {
			name = "waiting-record-with-active-lease"
		}
		t.Run(name, func(t *testing.T) {
			f := newAgentExecutionFixture(t)
			s := f.service()
			dsl := agentMessageDSL("completed graph")
			if waiting {
				dsl = agentWaitingDSL()
			}
			row := f.create(t, s, f.owner, dsl, "me")
			runID := f.reserveRun(t, s)
			f.journal.Event("reserve-agent-finalization-barrier", map[string]any{"run_id": runID, "script": "agentFinalizeScript", "waiting_transition": waiting})
			barrier := &agentFinalizeBarrier{runID: runID, entered: make(chan struct{}), release: make(chan struct{})}
			t.Cleanup(barrier.open)
			f.redis.AddHook(barrier)
			ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
			defer cancel()
			events, code, err := s.RunAgent(ctx, f.owner, row.ID, &AgentRunRequest{Query: "barrier"})
			assertAgentSuccess(t, code, err)
			if events == nil {
				t.Fatal("execution events missing")
			}
			ensureAgentIntegrationRunCleanup(t, cancel, events, barrier.open)
			select {
			case <-barrier.entered:
			case <-ctx.Done():
				t.Fatal("finalization Eval never reached registered barrier")
			}
			if count, err := f.redisRead.Exists(t.Context(), agentRecordKey(runID)+":lock").Result(); err != nil || count != 1 {
				t.Fatal("finalization barrier requires an active lease")
			}
			if record := f.record(t, runID); record.Status != "running" {
				t.Fatalf("expected prior running record, got %s", record.Status)
			}
			if waiting {
				// Reproduce a producer that persisted its waiting record while still
				// holding the execution lease. Cancel must flag the active run; the
				// pending finalizer must then atomically win over this stale waiting state.
				if count, err := f.redisRead.Exists(t.Context(), "agent:cp:"+runID).Result(); err != nil || count != 1 {
					t.Fatal("real UserFillUp checkpoint absent at barrier")
				}
				record := f.record(t, runID)
				record.Status = "waiting"
				record.InterruptIDs = []string{"barrier-persisted-interrupt"}
				f.journal.Event("inject-owned-waiting-record-with-held-lease", map[string]any{"run_id": runID, "key": agentRecordKey(runID)})
				raw, err := json.Marshal(record)
				if err != nil {
					t.Fatal(err)
				}
				if err := f.redisRead.Set(t.Context(), agentRecordKey(runID), raw, agentExecutionTTL).Err(); err != nil {
					t.Fatal(err)
				}
			}
			if err := NewTaskService(f.db, f.redis).Cancel(t.Context(), f.record(t, runID).SessionID, f.owner); err != nil {
				t.Fatal(err)
			}
			expected := "running"
			if waiting {
				expected = "waiting"
			}
			if record := f.record(t, runID); record.Status != expected {
				t.Fatalf("active cancellation unexpectedly finalized before held lease: %s", record.Status)
			}
			if count, err := f.redisRead.Exists(t.Context(), agentRecordKey(runID)+":cancel").Result(); err != nil || count != 1 {
				t.Fatal("active cancellation signal was not durably committed")
			}
			barrier.open()
			received := collectAgentIntegrationEvents(t, ctx, events)
			assertAgentCancelledRecord(t, f, runID, received)
			f.journal.Event("agent-cancel-finalization-race-readback", map[string]any{"run_id": runID, "initial_status": expected, "final_status": "cancelled", "checkpoint_absent": true, "lease_absent": true})
		})
	}
}

type agentStalledModel struct {
	entered chan struct{}
	once    sync.Once
}

func (m *agentStalledModel) Generate(ctx context.Context, _ []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	m.once.Do(func() { close(m.entered) })
	<-ctx.Done()
	return nil, ctx.Err()
}
func (m *agentStalledModel) Stream(ctx context.Context, messages []*schema.Message, opts ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	_, err := m.Generate(ctx, messages, opts...)
	return nil, err
}
func (m *agentStalledModel) WithTools([]*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	return m, nil
}

func TestAgentExecutionIntegrationCancelActiveModel(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	stalled := &agentStalledModel{entered: make(chan struct{})}
	s.modelResolver = func(_ context.Context, _ *gorm.DB, tenantID, modelID string) (model.ToolCallingChatModel, error) {
		if tenantID != f.owner || modelID != "9007199254740993" {
			return nil, fmt.Errorf("unexpected authorized stalled model identity")
		}
		return stalled, nil
	}
	dsl := json.RawMessage(`{"components":{"begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["llm"]},"llm":{"obj":{"component_name":"LLM","params":{"model_id":9007199254740993,"user_prompt":"{{sys.query}}"}},"upstream":["begin"],"downstream":["message"]},"message":{"obj":{"component_name":"Message","params":{"text":"{{llm@content}}"}},"upstream":["llm"],"downstream":[]}}}`)
	row := f.create(t, s, f.owner, dsl, "me")
	runID := f.reserveRun(t, s)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	events, code, err := s.RunAgent(ctx, f.owner, row.ID, &AgentRunRequest{Query: "wait in controlled model"})
	assertAgentSuccess(t, code, err)
	ensureAgentIntegrationRunCleanup(t, cancel, events, nil)
	select {
	case <-stalled.entered:
	case <-ctx.Done():
		t.Fatal("controlled model was never invoked")
	}
	if err := NewTaskService(f.db, f.redis).Cancel(t.Context(), f.record(t, runID).SessionID, f.owner); err != nil {
		t.Fatal(err)
	}
	received := collectAgentIntegrationEvents(t, ctx, events)
	assertAgentCancelledRecord(t, f, runID, received)
}

// A failing assertion still joins the service goroutine before exact-key cleanup,
// preventing a late finalizer from recreating keys after the fixture deletes them.
func ensureAgentIntegrationRunCleanup(t *testing.T, cancel context.CancelFunc, events <-chan AgentRunEvent, release func()) {
	t.Helper()
	t.Cleanup(func() {
		if release != nil {
			release()
		}
		cancel()
		timer := time.NewTimer(7 * time.Second)
		defer timer.Stop()
		for {
			select {
			case _, ok := <-events:
				if !ok {
					return
				}
			case <-timer.C:
				t.Error("agent run survived cancellation and cleanup join")
				return
			}
		}
	})
}

func TestAgentExecutionIntegrationFileDescriptorForm(t *testing.T) {
	f := newAgentExecutionFixture(t)
	svc := f.service()
	dsl := json.RawMessage(`{"components":{"wait":{"obj":{"component_name":"UserFillUp","params":{"inputs":{"upload":{"type":"file"},"note":{"type":"text"}}}},"downstream":["done"],"upstream":[]},"done":{"obj":{"component_name":"Message","params":{"text":"{{wait@upload.0.id}} / {{wait@note}}"}},"upstream":["wait"],"downstream":[]}}}`)
	row := f.create(t, svc, f.owner, dsl, "me")
	runID := f.reserveRun(t, svc)
	events, code, err := svc.RunAgent(t.Context(), f.owner, row.ID, &AgentRunRequest{Query: "must not fill a form"})
	if err != nil || code != common.CodeSuccess {
		t.Fatal(code, err)
	}
	frames := collectAgentIntegrationEvents(t, t.Context(), events)
	wait := frames[len(frames)-1]
	interrupt, _ := wait.Data["interrupt_id"].(string)
	if wait.Event != "waiting_for_user" || interrupt == "" || wait.RunID != runID {
		t.Fatal(wait)
	}
	if n, err := f.redisRead.Exists(t.Context(), "agent:cp:"+runID).Result(); err != nil || n != 1 {
		t.Fatal("missing real checkpoint", err)
	}
	values := map[string]any{"upload": []any{map[string]any{"id": "opaque-descriptor", "name": "example.txt"}}, "note": "approved"}
	events, code, err = svc.RunAgent(t.Context(), f.owner, row.ID, &AgentRunRequest{RunID: runID, InterruptID: interrupt, Resume: values})
	if err != nil || code != common.CodeSuccess {
		t.Fatal(code, err)
	}
	frames = collectAgentIntegrationEvents(t, t.Context(), events)
	var message string
	for _, ev := range frames {
		if ev.Event == "message" {
			message, _ = ev.Data["content"].(string)
		}
	}
	if message != "opaque-descriptor / approved" || frames[len(frames)-1].Event != "workflow_finished" {
		t.Fatalf("resume frames: %v", frames)
	}
	if n, err := f.redisRead.Exists(t.Context(), "agent:cp:"+runID, agentRecordKey(runID)+":lock").Result(); err != nil || n != 0 {
		t.Fatal("checkpoint survived", err)
	}
	f.journal.Event("opaque-file-form-resumed", map[string]any{"run_id": runID, "interrupt_id": interrupt, "message": message, "checkpoint_absent": true})
}

func TestAgentExecutionIntegrationWebhookUsesAuthorizedSnapshot(t *testing.T) {
	f := newAgentExecutionFixture(t)
	svc := f.service()
	row := f.create(t, svc, f.owner, agentMessageDSL("from webhook"), "team")
	ctx := t.Context()
	if _, err := svc.LoadCanvasByID(ctx, f.revoked, row.ID); err == nil {
		t.Fatal("revoked member saw canvas")
	}
	cv, err := svc.LoadCanvasByID(ctx, f.team, row.ID)
	if err != nil {
		t.Fatal(err)
	}
	runID := f.reserveRun(t, svc)
	events, err := svc.RunAgentWithWebhook(ctx, f.team, cv, map[string]any{"body": map[string]any{"count": 0}})
	if err != nil {
		t.Fatal(err)
	}
	var received bool
	for ev := range events {
		if ev.Type == "message" && strings.Contains(ev.Data, "from webhook") {
			received = true
		}
		if ev.Type == "error" {
			t.Fatal("webhook run failed")
		}
	}
	rec := f.record(t, runID)
	if !received || rec.ActorID != f.team || rec.Status != "succeeded" || rec.Input["webhook_payload"] == nil || !bytes.Contains(rec.DSL, []byte("9007199254740993")) {
		t.Fatal("invalid actor, payload, terminal status or rounded DSL")
	}
}

func TestAgentExecutionIntegrationDraftVersions(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	row := f.create(t, s, f.owner, agentMessageDSL("initial"), "team")
	save := func(text, title string) {
		t.Helper()
		_, code, err := s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{DSL: agentMessageDSL(text), Title: &title})
		assertAgentSuccess(t, code, err)
	}
	_, code, err := s.UpdateAgent(t.Context(), f.team, row.ID, &SaveAgentRequest{DSL: agentMessageDSL("unauthorized")})
	assertAgentDenied(t, code, err)
	if f.versionCount(t, row.ID) != 0 {
		t.Fatal("non-owner created a draft")
	}
	save("edited", "first")
	var first string
	if err := f.read.QueryRow("SELECT id FROM t_ai_user_canvas_version WHERE user_canvas_id=$1 AND NOT release", row.ID).Scan(&first); err != nil {
		t.Fatal(err)
	}
	save("edited", "renamed")
	var title, exact string
	if err := f.read.QueryRow("SELECT title,dsl#>>'{globals,exact_id}' FROM t_ai_user_canvas_version WHERE id=$1 AND NOT release", first).Scan(&title, &exact); err != nil || !strings.HasPrefix(title, "agent-test_renamed_") || exact != "9007199254740993" || f.versionCount(t, row.ID) != 1 {
		t.Fatalf("draft not replaced with exact values %s %s %v", title, exact, err)
	}
	published, code, err := s.PublishAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	if !published.Release || published.ID != first || f.versionCount(t, row.ID) != 1 || !f.canvasRelease(t, row.ID) {
		t.Fatal("publish did not promote matching draft atomically")
	}
	var wg sync.WaitGroup
	for range 6 {
		wg.Go(func() {
			_, code, err := s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{DSL: agentMessageDSL("edited")})
			if code != common.CodeSuccess || err != nil {
				t.Errorf("concurrent draft %d %v", code, err)
			}
		})
	}
	wg.Wait()
	if f.canvasRelease(t, row.ID) || f.versionCount(t, row.ID) != 2 {
		t.Fatal("concurrent same-DSL saves should keep one draft beside the release")
	}
	for n := 0; n < 22; n++ {
		save(fmt.Sprint(n), strings.Repeat("字", 255))
	}
	rows, code, err := s.ListVersions(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	if len(rows) != 21 || rows[0].Release {
		t.Fatalf("expected newest draft, 20 drafts and 1 release, got %d", len(rows))
	}
	var messages string
	if err := f.read.QueryRow("SELECT string_agg(dsl #>> '{components,message,obj,params,text}', ',' ORDER BY create_time) FROM t_ai_user_canvas_version WHERE user_canvas_id=$1 AND NOT release", row.ID).Scan(&messages); err != nil || messages != "2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21" {
		t.Fatalf("wrong retained drafts %q: %v", messages, err)
	}
	var original string
	if err := f.read.QueryRow("SELECT dsl#>>'{components,message,obj,params,text}' FROM t_ai_user_canvas_version WHERE id=$1 AND release", first).Scan(&original); err != nil || original != "edited" {
		t.Fatal("release overwritten or removed", err)
	}
	f.journal.Event("draft-version-readback", map[string]any{"exact": exact, "matching_writers": 6, "retained": messages, "release_unchanged": true})
}

func TestAgentExecutionIntegrationDraftRollback(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	row := f.create(t, s, f.owner, agentMessageDSL("before"), "me")
	_, code, err := s.PublishAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	f.journal.Event("reserve-version-failure", map[string]any{"table": "usr_ai.t_ai_user_canvas_version", "constraint": "draft_failure"})
	f.exec(t, "ALTER TABLE t_ai_user_canvas_version ADD CONSTRAINT draft_failure CHECK (release)")
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{DSL: agentMessageDSL("failed"), Title: agentTestString("wrong")})
	if err == nil || code != common.CodeServerError {
		t.Fatal("draft failure not reported", code, err)
	}
	var before, title string
	if err := f.read.QueryRow("SELECT dsl#>>'{components,message,obj,params,text}',title FROM t_ai_user_canvases WHERE id=$1 AND release", row.ID).Scan(&before, &title); err != nil || before != "before" || title != *row.Title || f.versionCount(t, row.ID) != 1 {
		t.Fatal("failed draft was partially committed", err)
	}
	f.exec(t, "ALTER TABLE t_ai_user_canvas_version DROP CONSTRAINT draft_failure")
	_, code, err = s.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{DSL: agentMessageDSL("retry")})
	assertAgentSuccess(t, code, err)
	if f.versionCount(t, row.ID) != 2 || f.canvasRelease(t, row.ID) {
		t.Fatal("retry lost the release or failed to save draft")
	}
}

func TestAgentExecutionIntegrationSearchToDocument(t *testing.T) {
	f := newAgentExecutionFixture(t)
	svc := f.service()
	f.journal.Event("reserve-search-test-endpoint", map[string]any{"host": "127.0.0.1", "port": 0})
	search := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil || body["query"] != "find report" || r.Header.Get("X-API-Key") != "" || r.URL.Path != "/v1/search/public" {
			t.Error("invalid search request")
		}
		_, _ = w.Write([]byte(`{"results":[{"title":"Example","url":"https://example.org","snippet":"source text","description":"unused"}]}`))
	}))
	t.Cleanup(func() {
		search.Close()
		f.journal.Event("closed-search-test-endpoint", map[string]any{"address": search.Listener.Addr().String()})
	})
	t.Setenv("KEENABLE_API_URL", search.URL)
	store := newMemoryAgentUploadStore()
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(previous) })

	dsl := json.RawMessage(`{"version":1,"components":{
		"begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["search"]},
		"search":{"obj":{"component_name":"KeenableSearch","params":{"query":"{sys.query}"}},"upstream":["begin"],"downstream":["document"]},
		"document":{"obj":{"component_name":"DocGenerator","params":{"output_format":"txt","filename":"report","content":"Search results {search@formalized_content}","add_timestamp":false}},"upstream":["search"],"downstream":["message"]},
		"message":{"obj":{"component_name":"Message","params":{"content":["Ready{document@download}"]}},"upstream":["document"],"downstream":[]}
	}}`)
	row := f.create(t, svc, f.owner, dsl, "me")
	sessionID := agentTestID()
	key := agentSessionKey(f.owner, row.ID, sessionID)
	f.journal.Event("reserve-agent-document-session", map[string]any{"table": "usr_ai.t_ai_api4conversations", "id": sessionID, "redis_key": key})
	if count, err := f.redisRead.Exists(t.Context(), key).Result(); err != nil || count != 0 {
		t.Fatal("session key must be absent before test")
	}
	f.keys = append(f.keys, key)
	f.exec(t, `CREATE TABLE usr_ai.t_ai_api4conversations(id varchar(32) PRIMARY KEY,dialog_id varchar(32),user_id varchar(32),source text,message jsonb,reference jsonb,dsl jsonb,round bigint DEFAULT 0,update_time bigint,update_date timestamptz)`)
	f.exec(t, `INSERT INTO t_ai_api4conversations (id,dialog_id,user_id,source,message,reference) VALUES (?, ?, ?, 'agent','[]','[]')`, sessionID, row.ID, f.owner)
	runID := f.reserveRun(t, svc)
	events := f.run(t, svc, f.owner, row.ID, &AgentRunRequest{Query: "find report", sessionID: sessionID})
	if f.record(t, runID).Status != "succeeded" {
		t.Fatalf("workflow failed: %+v", events)
	}
	message := agentEvent(t, events, "message").Data
	end := agentEvent(t, events, "message_end").Data
	final, ok := agentEvent(t, events, "workflow_finished").Data["outputs"].(map[string]any)
	if !ok || message["content"] != "Ready" || final["content"] != "Ready" {
		t.Fatalf("unexpected workflow output: %v", events)
	}
	var docID string
	for _, frame := range []map[string]any{message, end, final} {
		files, ok := frame["downloads"].([]map[string]any)
		if !ok || len(files) != 1 || files[0]["filename"] != "report.txt" || files[0]["bytes"] != nil || files[0]["content"] != nil {
			t.Fatalf("unexpected downloads: %v", frame)
		}
		if docID != "" && docID != files[0]["doc_id"] {
			t.Fatal("inconsistent attachment")
		}
		docID, _ = files[0]["doc_id"].(string)
	}
	for _, frame := range []map[string]any{message, end} {
		ref, _ := frame["reference"].(map[string]any)
		if ref["total"] != 1 || len(ref["chunks"].([]any)) != 1 || len(ref["doc_aggs"].([]any)) != 1 {
			t.Fatalf("missing retrieval payload: %v", frame)
		}
	}
	payload, err := store.Get(t.Context(), f.owner, docID)
	if err != nil || !strings.Contains(string(payload), "source text") || strings.Contains(string(payload), "unused") {
		t.Fatalf("stored text: %q err=%v", payload, err)
	}
	var content, file, source string
	var total int
	err = f.read.QueryRowContext(t.Context(), `SELECT message->1->>'content', message->1->'downloads'->0->>'doc_id', reference->0->'chunks'->0->>'url', (reference->0->>'total')::int FROM t_ai_api4conversations WHERE id=$1`, sessionID).Scan(&content, &file, &source, &total)
	if err != nil || content != "Ready" || file != docID || source != "https://example.org" || total != 1 {
		t.Fatalf("session readback: %q %q %q %d err=%v", content, file, source, total, err)
	}
	f.journal.Event("agent-document-readback", map[string]any{"message_end": true, "workflow_finished": true, "document": file, "references": total})
}

// Use the owned scratch reader at the dialer seam. PostgreSQL, the read-only
// transaction, result scanning and independent readback are real.
func TestAgentExecutionIntegrationExeSQL(t *testing.T) {
	for _, write := range []bool{false, true} {
		t.Run(fmt.Sprintf("function_write_%t", write), func(t *testing.T) {
			f := newAgentExecutionFixture(t)
			f.journal.Event("reserve-agent-sql-sequence", map[string]any{"sequence": "usr_ai.readonly_counter", "write": write})
			f.exec(t, "CREATE SEQUENCE usr_ai.readonly_counter")
			query := "SELECT 'a;b' AS note; SELECT $$second;value$$ AS value"
			if write {
				query = "SELECT nextval('usr_ai.readonly_counter')"
			}
			tool := agenttool.NewExeSQLTool(agenttool.ExeSQLConnParams{DBType: "postgres", Host: "db.example.invalid", Port: 5432, Username: "reader", Database: "fixture", SQL: query}).WithExeSQLDialer(func(driver, dsn string) (*sql.DB, error) {
				if driver != "postgres" {
					t.Fatal("unexpected driver")
				}
				return f.read, nil
			})
			raw, err := tool.InvokableRun(t.Context(), "{}")
			if write {
				if err == nil || !strings.Contains(err.Error(), "read-only transaction") {
					t.Fatal("expected real read-only refusal")
				}
			} else {
				var result struct {
					Rows []map[string]any
					Sets []struct{ Count int } `json:"result_sets"`
				}
				if err != nil || json.Unmarshal([]byte(raw), &result) != nil || len(result.Rows) != 2 || result.Rows[0]["note"] != "a;b" || result.Rows[1]["value"] != "second;value" || len(result.Sets) != 2 || result.Sets[0].Count != 1 || result.Sets[1].Count != 1 {
					t.Fatal("SQL batch lost result boundaries")
				}
			}
			var unchanged bool
			if err := f.db.Raw("SELECT NOT is_called FROM usr_ai.readonly_counter").Scan(&unchanged).Error; err != nil || !unchanged {
				t.Fatal("sequence changed unexpectedly")
			}
			f.journal.Event("agent-sql-sequence-readback", map[string]any{"unchanged": unchanged, "write": write})
		})
	}
}

// Only the document index is controlled. The Agent runner, knowledge base
// permissions, document lookup, session persistence and Redis are real.
type agentRetrievalEngine struct {
	engine.DocEngine
	requests []*types.SearchRequest
}

func (e *agentRetrievalEngine) Search(_ context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	e.requests = append(e.requests, req)
	if len(req.KbIDs) == 1 && req.KbIDs[0] == "kb-2" {
		return &types.SearchResult{Chunks: []map[string]any{{"id": "chunk-2", "doc_id": "doc-2", "kb_id": "kb-2", "docnm_kwd": "second", "content_ltks": "budget plan", "content_with_weight": "second budget plan"}}, Total: 1}, nil
	}
	return &types.SearchResult{Chunks: []map[string]any{{"id": "chunk-1", "doc_id": "doc-1", "kb_id": "kb-1", "docnm_kwd": "report", "content_ltks": "budget plan", "content_with_weight": "budget plan {sys.query} {{sys.query}}"}}, Total: 1}, nil
}
func (*agentRetrievalEngine) GetDocIDs(rows []map[string]any) []string {
	return []string{rows[0]["id"].(string)}
}
func (*agentRetrievalEngine) GetFields(chunks []map[string]any, _ []string) map[string]map[string]any {
	return map[string]map[string]any{chunks[0]["id"].(string): chunks[0]}
}
func (*agentRetrievalEngine) GetAggregation(_ []map[string]any, _ string) []map[string]any {
	return nil
}
func (*agentRetrievalEngine) GetHighlight(_ []map[string]any, _ []string, _ string) map[string]string {
	return nil
}

// Exercise the real tenant binding, provider catalog, Agent and scoped
// retrieval. Only the external provider and document index are controlled.
func TestAgentExecutionIntegrationAliyunRetrieval(t *testing.T) {
	f := newAgentExecutionFixture(t)
	svc := f.service()
	svc.modelResolver = resolveAgentModel
	if nlp.GetQueryBuilder() == nil {
		if err := nlp.InitQueryBuilder(filepath.Join("..", "..", "resource", "wordnet")); err != nil {
			t.Fatal(err)
		}
	}
	index := &agentRetrievalEngine{}
	old := agenttool.GetRetrievalService()
	agenttool.SetRetrievalService(agenttool.NewNLPRetrievalAdapterFromDeps(index))
	t.Cleanup(func() { agenttool.SetRetrievalService(old) })
	provider, instance, modelID := agentTestID(), agentTestID(), agentTestID()
	sid := agentTestID()
	f.journal.Event("reserve-qwen-chat", map[string]any{"tenant": f.owner, "provider": provider, "instance": instance, "model": modelID, "dataset": "kb-1", "document": "doc-1", "session": sid})
	membership := agentTestID()
	f.journal.Event("reserve-agent-membership", map[string]any{"id": membership, "user_id": f.owner, "tenant_id": f.owner, "role": "owner", "status": "1"})
	f.exec(t, `INSERT INTO t_ai_user_tenants(id,user_id,tenant_id,role,status) VALUES(?,?,?,'owner','1')`, membership, f.owner, f.owner)
	var calls atomic.Int32
	server := registeredModelServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		round := calls.Add(1)
		var body struct {
			Model    string
			Stream   bool
			Choice   string `json:"tool_choice"`
			Messages []models.Message
			Tools    []struct {
				Function struct {
					Name       string
					Parameters struct {
						Properties map[string]any
						Required   []string
					}
				}
			}
		}
		if r.URL.Path != "/edge/compatible-mode/v1/chat/completions" || r.Header.Get("Authorization") != "Bearer owned-test" || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "qwen-flash" || len(body.Messages) == 0 || len(body.Tools) != 1 {
			t.Error("wrong tenant endpoint, model, messages or tool count")
			http.Error(w, "bad request", 400)
			return
		}
		fn := body.Tools[0].Function
		if fn.Name != "search_my_dateset" || len(fn.Parameters.Properties) != 1 || fn.Parameters.Properties["query"] == nil || strings.Join(fn.Parameters.Required, ",") != "query" {
			t.Errorf("exposed unexpected retrieval arguments %#v", fn)
		}
		last := body.Messages[len(body.Messages)-1]
		var answer map[string]any
		reason := "stop"
		switch round {
		case 1:
			if body.Choice != "auto" || last.Role != "user" || last.Content != "budget plan" {
				t.Error("missing user prompt or initial tool choice")
			}
			call := map[string]any{"id": "search-1", "type": "function", "function": map[string]string{"name": fn.Name, "arguments": `{"query":"budget plan"}`}}
			if body.Stream {
				call["index"] = 0
			}
			answer = map[string]any{"role": "assistant", "content": nil, "tool_calls": []any{call}}
			reason = "tool_calls"
		case 2:
			if body.Choice != "none" || last.Role != "tool" || last.ToolCallID != "search-1" || !strings.Contains(fmt.Sprint(last.Content), "budget plan") || len(body.Messages) < 3 || len(body.Messages[len(body.Messages)-2].ToolCalls) != 1 {
				t.Error("tool result or Qwen continuation missing")
			}
			answer = map[string]any{"role": "assistant", "content": "grounded result"}
		default:
			t.Error("unexpected provider call")
			http.Error(w, "unexpected request", 400)
			return
		}
		field := "message"
		if body.Stream {
			field = "delta"
		}
		wire, err := json.Marshal(map[string]any{"choices": []any{map[string]any{field: answer, "finish_reason": reason}}, "usage": map[string]any{"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}})
		if err != nil {
			t.Error(err)
			return
		}
		if body.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "data: %s\n\ndata: [DONE]\n\n", wire)
		} else {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write(wire)
		}
	}))
	defer server.Close()
	extra, err := EncodeProviderInstanceExtra("default", server.URL+"/edge")
	if err != nil {
		t.Fatal(err)
	}
	if err := f.db.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}, &entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	for _, row := range []any{
		&entity.TenantModelProvider{ID: provider, TenantID: f.owner, ProviderName: "Tongyi-Qianwen"},
		&entity.TenantModelInstance{ID: instance, ProviderID: provider, InstanceName: "isolated", APIKey: "owned-test", Extra: extra},
		&entity.TenantModel{ID: modelID, InstanceID: instance, ProviderID: provider, ModelName: "qwen-flash", ModelType: int(entity.ModelTypeChat)},
	} {
		if err := f.db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	f.exec(t, `CREATE TABLE usr_ai.t_ai_knowledgebases(id varchar(32) PRIMARY KEY, tenant_id varchar(32), created_by varchar(32), status varchar(1), permission text, name text);
 CREATE TABLE usr_ai.t_ai_documents(id varchar(32) PRIMARY KEY,kb_id varchar(32));`)
	f.exec(t, `INSERT INTO t_ai_knowledgebases(id, tenant_id, created_by, status, permission, name) VALUES ('kb-1', ?, ?, '1','team','shared')`, f.owner, f.owner)
	f.exec(t, `INSERT INTO t_ai_documents(id,kb_id) VALUES ('doc-1','kb-1')`)
	dsl := json.RawMessage(fmt.Sprintf(`{"components":{
 "begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["source"]},
 "source":{"obj":{"component_name":"Agent","params":{"model_id":%q,"user_prompt":"{{sys.query}}","max_rounds":6,"tools":[{"component_name":"Retrieval","params":{"dataset_ids":["kb-1"],"top_n":3,"top_k":99}}]}},"upstream":["begin"],"downstream":["answer"]},
 "answer":{"obj":{"component_name":"Message","params":{"content":["{{source@content}}"]}},"upstream":["source"],"downstream":[]}
 }}`, modelID))
	row := f.create(t, svc, f.owner, dsl, "me")
	key := agentSessionKey(f.owner, row.ID, sid)
	f.journal.Event("reserve-qwen-session", map[string]any{"key": key})
	if count, err := f.redisRead.Exists(t.Context(), key).Result(); err != nil || count != 0 {
		t.Fatal("expected fresh session")
	}
	f.keys = append(f.keys, key)
	f.exec(t, `INSERT INTO t_ai_api4conversations (id,dialog_id,user_id,source,message,reference) VALUES (?, ?, ?, 'agent','[]','[]')`, sid, row.ID, f.owner)
	run := f.reserveRun(t, svc)
	out := f.run(t, svc, f.owner, row.ID, &AgentRunRequest{Query: "budget plan", sessionID: sid})
	if f.record(t, run).Status != "succeeded" || calls.Load() != 2 || len(index.requests) != 1 || strings.Join(index.requests[0].KbIDs, ",") != "kb-1" || strings.Join(index.requests[0].IndexNames, ",") != "multirag_"+f.owner {
		t.Fatalf("tool loop failed, model calls=%d index requests=%d events=%v", calls.Load(), len(index.requests), out)
	}
	check := func() {
		t.Helper()
		var ok bool
		err := f.read.QueryRowContext(t.Context(), `SELECT round=1 AND jsonb_array_length(message)=2 AND message->1->>'content'='grounded result' AND reference->0->'chunks'->0->>'chunk_id'='chunk-1' FROM t_ai_api4conversations WHERE id=$1 AND user_id=$2`, sid, f.owner).Scan(&ok)
		if err != nil || !ok {
			t.Fatal("invalid persisted tool answer/references", err)
		}
	}
	check()
	f.exec(t, `UPDATE tenant_model SET extra='{"max_tokens":8192,"is_tools":false}' WHERE id=?`, modelID)
	failed := f.reserveRun(t, svc)
	rejected := f.run(t, svc, f.owner, row.ID, &AgentRunRequest{Query: "budget plan", sessionID: sid, previousRun: run})
	msg := fmt.Sprint(agentEvent(t, rejected, "error").Data["message"])
	if f.record(t, failed).Status != "failed" || msg == "" || strings.Contains(msg, "storage error") || strings.Contains(msg, "owned-test") || calls.Load() != 2 || len(index.requests) != 1 {
		t.Fatalf("disabled tools reached execution or misclassified: %v", rejected)
	}
	check()
}

func TestAgentExecutionIntegrationRetrievalMessage(t *testing.T) {
	f := newAgentExecutionFixture(t)
	svc := f.service()
	if nlp.GetQueryBuilder() == nil {
		if err := nlp.InitQueryBuilder(filepath.Join("..", "..", "resource", "wordnet")); err != nil {
			t.Fatal(err)
		}
	}
	index := &agentRetrievalEngine{}
	previous := agenttool.GetRetrievalService()
	agenttool.SetRetrievalService(agenttool.NewNLPRetrievalAdapterFromDeps(index))
	t.Cleanup(func() { agenttool.SetRetrievalService(previous) })

	dsl := json.RawMessage(`{"version":1,"components":{
		"begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["search"]},
		"search":{"obj":{"component_name":"Retrieval","params":{"dataset_ids":[],"kb_ids":["kb-1"],"top_n":3,"top_k":99}},"upstream":["begin"],"downstream":["message"]},
		"message":{"obj":{"component_name":"Message","params":{"content":[""]}},"upstream":["search"],"downstream":[]}
	}}`)
	row := f.create(t, svc, f.owner, dsl, "team")
	sessionID := agentTestID()
	key := agentSessionKey(f.team, row.ID, sessionID)
	f.journal.Event("reserve-agent-retrieval-fixture", map[string]any{
		"tables":     []string{"usr_ai.t_ai_knowledgebases", "usr_ai.t_ai_documents", "usr_ai.t_ai_api4conversations"},
		"dataset_id": "kb-1", "document_id": "doc-1", "session_id": sessionID, "redis_key": key,
	})
	if count, err := f.redisRead.Exists(t.Context(), key).Result(); err != nil || count != 0 {
		t.Fatal("session key must be absent before test")
	}
	f.keys = append(f.keys, key)
	f.exec(t, `CREATE TABLE usr_ai.t_ai_knowledgebases(id varchar(32) PRIMARY KEY, tenant_id varchar(32), created_by varchar(32), status varchar(1), permission text, name text);
 CREATE TABLE usr_ai.t_ai_documents(id varchar(32) PRIMARY KEY,kb_id varchar(32));
 CREATE TABLE usr_ai.t_ai_api4conversations(id varchar(32) PRIMARY KEY,dialog_id varchar(32),user_id varchar(32),source text,message jsonb,reference jsonb,dsl jsonb,round bigint DEFAULT 0,update_time bigint,update_date timestamptz)`)
	f.exec(t, `INSERT INTO t_ai_knowledgebases(id, tenant_id, created_by, status, permission, name) VALUES ('kb-1', ?, ?, '1','team','shared')`, f.owner, f.owner)
	f.exec(t, `INSERT INTO t_ai_documents(id, kb_id) VALUES ('doc-1','kb-1')`)
	f.exec(t, `INSERT INTO t_ai_api4conversations (id,dialog_id,user_id,source,message,reference) VALUES (?, ?, ?, 'agent','[]','[]')`, sessionID, row.ID, f.team)

	t.Run("independent retrieval tools", func(t *testing.T) {
		f.journal.Event("reserve-agent-second-source", map[string]any{"document_id": "doc-2", "dataset_id": "kb-2"})
		tx := f.db.WithContext(t.Context()).Begin()
		if tx.Error != nil {
			t.Fatal(tx.Error)
		}
		defer tx.Rollback()
		if err := tx.Exec(`INSERT INTO t_ai_knowledgebases(id,tenant_id,created_by,status,permission,name) VALUES ('kb-2',?,?,'1','team','second')`, f.owner, f.owner).Error; err != nil {
			t.Fatal(err)
		}
		if err := tx.Exec(`INSERT INTO t_ai_documents(id,kb_id) VALUES ('doc-2','kb-2')`).Error; err != nil {
			t.Fatal(err)
		}
		isolated := &agentRetrievalEngine{}
		saved := agenttool.GetRetrievalService()
		agenttool.SetRetrievalService(agenttool.NewNLPRetrievalAdapterFromDeps(isolated))
		t.Cleanup(func() { agenttool.SetRetrievalService(saved) })
		tools, err := agenttool.BuildAll([]string{"Retrieval", "Retrieval"}, map[string]map[string]any{
			"search_my_dateset_0": {"dataset_ids": []string{"kb-1"}},
			"search_my_dateset_1": {"dataset_ids": []string{"kb-2"}},
		})
		if err != nil || len(tools) != 2 {
			t.Fatal(err)
		}
		state := runtime.NewCanvasState("repeat", "task")
		state.SetSys("user_id", f.team)
		state.SetSys("tenant_id", f.team)
		ctx := runtime.WithComponentDB(runtime.WithState(t.Context(), state), tx)
		for i, item := range tools {
			doc := fmt.Sprintf("doc-%d", i+1)
			dataset := fmt.Sprintf("kb-%d", i+1)
			reply, err := item.(*agenttool.RetrievalTool).InvokableRun(ctx, `{"query":"budget plan"}`)
			chunks := state.GetRetrievalChunks()
			if err != nil || !strings.Contains(reply, doc) || len(chunks) == 0 || chunks[len(chunks)-1]["document_id"] != doc {
				t.Fatalf("tool %d references: %v, %v", i, chunks, err)
			}
			if len(isolated.requests) != i+1 || strings.Join(isolated.requests[i].KbIDs, ",") != dataset {
				t.Fatal("wrong retrieval scope")
			}
		}
		if err := tx.Exec(`UPDATE t_ai_knowledgebases SET permission='me' WHERE id='kb-2'`).Error; err != nil {
			t.Fatal(err)
		}
		if _, err = tools[1].(*agenttool.RetrievalTool).InvokableRun(ctx, `{"query":"budget plan"}`); err == nil || len(isolated.requests) != 2 {
			t.Fatal("second tool ignored withdrawn permission")
		}
	})

	t.Run("tool respects uncommitted dataset and document changes", func(t *testing.T) {
		tx := f.db.WithContext(t.Context()).Begin()
		if tx.Error != nil {
			t.Fatal(tx.Error)
		}
		defer tx.Rollback()
		state := runtime.NewCanvasState("run", "task")
		state.SetSys("user_id", f.team)
		state.SetSys("tenant_id", f.team)
		ctx := runtime.WithComponentDB(runtime.WithState(t.Context(), state), tx)
		if err := tx.Exec(`UPDATE t_ai_knowledgebases SET permission='me' WHERE id='kb-1'`).Error; err != nil {
			t.Fatal(err)
		}
		const args = `{"dataset_ids":["kb-1"],"query":"budget plan"}`
		if _, err := agenttool.NewRetrievalTool().InvokableRun(ctx, args); err == nil || len(index.requests) != 0 {
			t.Fatal("uncommitted access change bypassed by retrieval tool")
		}
		if err := tx.Exec(`UPDATE t_ai_knowledgebases SET permission='team' WHERE id='kb-1'`).Error; err != nil {
			t.Fatal(err)
		}
		if err := tx.Exec(`UPDATE t_ai_documents SET kb_id='outside' WHERE id='doc-1'`).Error; err != nil {
			t.Fatal(err)
		}
		isolated := &agentRetrievalEngine{}
		adapter := agenttool.NewNLPRetrievalAdapterFromDeps(isolated)
		rows, err := adapter.Search(ctx, tx, agenttool.RetrievalRequest{Query: "budget plan", DatasetIDs: []string{"kb-1"}})
		if err != nil || len(isolated.requests) != 1 || len(rows) != 0 {
			t.Fatalf("retrieval did not apply document scope on the caller's connection: rows=%d, err=%v", len(rows), err)
		}
	})

	runID := f.reserveRun(t, svc)
	events := f.run(t, svc, f.team, row.ID, &AgentRunRequest{Query: "budget plan", sessionID: sessionID})
	if f.record(t, runID).Status != "succeeded" {
		t.Fatalf("retrieval failed: %+v", events)
	}
	if len(index.requests) != 1 || strings.Join(index.requests[0].IndexNames, ",") != "multirag_"+f.owner || strings.Join(index.requests[0].KbIDs, ",") != "kb-1" {
		t.Fatalf("unexpected index scope: %+v", index.requests)
	}
	const want = "[ID:chunk-1] budget plan {sys.query} {{sys.query}}\n"
	message := agentEvent(t, events, "message").Data
	if message["content"] != want {
		t.Fatalf("expected literal retrieved text, got %v", message["content"])
	}
	for _, frame := range []map[string]any{message, agentEvent(t, events, "message_end").Data} {
		ref, _ := frame["reference"].(map[string]any)
		if ref["total"] != 1 || len(ref["chunks"].([]any)) != 1 || len(ref["doc_aggs"].([]any)) != 1 {
			t.Fatalf("unexpected references: %v", frame)
		}
	}
	checkStoredTurn := func() {
		t.Helper()
		var content, id, doc, dataset, name, agg string
		var messages, refs int
		err := f.read.QueryRowContext(t.Context(), `SELECT jsonb_array_length(message),jsonb_array_length(reference),message->1->>'content',
 reference->0->'chunks'->0->>'chunk_id',reference->0->'chunks'->0->>'doc_id',reference->0->'chunks'->0->>'dataset_id',
 reference->0->'chunks'->0->>'document_name',reference->0->'doc_aggs'->0->>'doc_id' FROM t_ai_api4conversations WHERE id=$1`, sessionID).Scan(&messages, &refs, &content, &id, &doc, &dataset, &name, &agg)
		if err != nil || messages != 2 || refs != 1 || content != want || id != "chunk-1" || doc != "doc-1" || dataset != "kb-1" || name != "report" || agg != doc {
			t.Fatalf("session readback: %d/%d %q %q %q %q %q %q err=%v", messages, refs, content, id, doc, dataset, name, agg, err)
		}
	}
	checkStoredTurn()

	f.exec(t, `UPDATE t_ai_knowledgebases SET permission='me' WHERE id='kb-1'`)
	// As in RunAgentChat, claim the next turn against the completed run.
	previousRun, err := f.redisRead.Get(t.Context(), key).Result()
	if err != nil || previousRun != runID {
		t.Fatal("completed retrieval run not bound to its session")
	}
	failedID := f.reserveRun(t, svc)
	events = f.run(t, svc, f.team, row.ID, &AgentRunRequest{Query: "budget plan", sessionID: sessionID, previousRun: previousRun})
	if f.record(t, failedID).Status != "failed" || len(index.requests) != 1 {
		t.Fatalf("revoked access reached document index: %v", events)
	}
	agentEvent(t, events, "error")
	for _, event := range events {
		if event.Event == "message" || event.Event == "message_end" {
			t.Fatal("revoked dataset emitted a message")
		}
	}
	checkStoredTurn()
	f.journal.Event("agent-retrieval-readback", map[string]any{"references": 1, "index_calls": len(index.requests), "revocation_preserved_turn": true})
}

func TestAgentExecutionIntegrationCategorize(t *testing.T) {
	f := newAgentExecutionFixture(t)
	svc := f.service()
	var requests atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		var req struct {
			Model    string
			Messages []struct{ Role, Content string }
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil ||
			req.Model != "fixture" || len(req.Messages) != 2 ||
			req.Messages[0].Role != "system" || !strings.Contains(req.Messages[0].Content, `USER: "hello" -> Greeting`) ||
			req.Messages[1].Role != "user" || !strings.Contains(req.Messages[1].Content, `USER: "hi"`) ||
			r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("unexpected bound classification request")
		}
		fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"Greeting"}}]}`)
	}))
	defer server.Close()
	svc.modelResolver = func(_ context.Context, _ *gorm.DB, tenant, id string) (model.ToolCallingChatModel, error) {
		if tenant != f.team || id != "9007199254740993" {
			return nil, errors.New("model unavailable")
		}
		name, key := "fixture", "fixture"
		driver := models.NewOpenAIModel(map[string]string{"default": server.URL}, models.URLSuffix{Chat: "chat/completions"})
		return models.NewEinoChatModel(models.NewChatModel(driver, &name, &models.APIConfig{APIKey: &key}), nil), nil
	}
	dsl := json.RawMessage(`{"components":{
        "begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["categorize"]},
        "categorize":{"obj":{"component_name":"Categorize","params":{
            "llm_id":9007199254740993,"query":"sys.query","message_history_window_size":0,
            "category_description":{"Greeting":{"description":"friendly","examples":["hello"],"to":["greeting"]},"Other":{"to":["other"]}}
        }},"upstream":["begin"],"downstream":["greeting","other"]},
        "greeting":{"obj":{"component_name":"Message","params":{"text":"selected {categorize@category_name}"}},"upstream":["categorize"],"downstream":[]},
        "other":{"obj":{"component_name":"Message","params":{"text":"wrong branch"}},"upstream":["categorize"],"downstream":[]}
    }}`)
	row := f.create(t, svc, f.owner, dsl, "team")
	runID := f.reserveRun(t, svc)
	events := f.run(t, svc, f.team, row.ID, &AgentRunRequest{Query: "hi"})
	if f.record(t, runID).Status != "succeeded" || requests.Load() != 1 {
		t.Fatalf("classification run failed: %v", events)
	}
	if content := agentEvent(t, events, "message").Data["content"]; content != "selected Greeting" {
		t.Fatalf("wrong branch: %v", content)
	}
	deniedID := f.reserveRun(t, svc)
	f.run(t, svc, f.owner, row.ID, &AgentRunRequest{Query: "hi"})
	if f.record(t, deniedID).Status != "failed" || requests.Load() != 1 {
		t.Fatal("unavailable model did not fail before provider call")
	}
}

// The real model adapter reads from a loopback provider blocked after the
// first content delta. A final-response splitter cannot pass this test.
func TestAgentExecutionIntegrationStreamingModel(t *testing.T) {
	for _, kind := range []string{"LLM", "Agent"} {
		for _, action := range []string{"success", "direct", "buffered", "provider-error", "cancel", "disconnect", "persist-error"} {
			t.Run(kind+"/"+action, func(t *testing.T) {
				template, want := "A[{{source@content}}]", "A[<think>想法</think>甲甲]"
				if action == "direct" {
					// Identical deltas are intentional. The terminal must not replay the full answer.
					template, want = "{{source@content}}", "<think>想法</think>甲甲"
				}
				events := runAgentStreamingModel(t, kind, action, template, want)
				var text strings.Builder
				endings, finished, failures, cancelled := 0, 0, 0, 0
				for _, event := range events {
					switch event.Event {
					case "message":
						text.WriteString(AgentMessageText(event.Data))
					case "message_end":
						endings++
					case "workflow_finished":
						finished++
						if event.Data["outputs"] != want {
							t.Fatal(event.Data)
						}
					case "error":
						failures++
					case "cancelled":
						cancelled++
					}
				}
				if action == "success" || action == "direct" || action == "buffered" {
					if text.String() != want || endings != 1 || finished != 1 || failures+cancelled != 0 {
						t.Fatal(text.String(), endings, finished, failures, cancelled)
					}
				} else {
					if finished+endings != 0 || !strings.HasPrefix(text.String(), "A[<think>想法</think>甲") {
						t.Fatal(text.String(), endings, finished)
					}
					if action == "cancel" && cancelled != 1 || (action == "provider-error" || action == "persist-error") && failures != 1 {
						t.Fatal(failures, cancelled)
					}
				}
			})
		}
	}
}

func runAgentStreamingModel(t *testing.T, kind, action, template, want string) []AgentRunEvent {
	t.Helper()
	f := newAgentExecutionFixture(t)
	svc := f.service()
	provider, instance, modelID := agentTestID(), agentTestID(), agentTestID()
	f.journal.Event("reserve-streaming-model-fixture", map[string]any{"tenant": f.owner, "provider": provider, "instance": instance, "model": modelID})
	if kind == "Agent" {
		if err := f.db.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
			t.Fatal(err)
		}
		for _, row := range []any{
			&entity.TenantModelProvider{ID: provider, TenantID: f.owner, ProviderName: "Moonshot"},
			&entity.TenantModelInstance{ID: instance, InstanceName: "loopback", ProviderID: provider, APIKey: "fixture"},
			&entity.TenantModel{ID: modelID, ProviderID: provider, InstanceID: instance, ModelName: "fixture", ModelType: int(entity.ModelTypeChat)},
		} {
			if err := f.db.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
	}
	release, closed := make(chan struct{}), make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	var calls atomic.Int32
	f.journal.Event("reserve-local-streaming-model", map[string]any{"host": "127.0.0.1", "port": 0})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) != 1 {
			http.Error(w, "unexpected retry", 500)
			return
		}
		defer close(closed)
		var req struct {
			Stream bool
			Model  string
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Stream != (action != "buffered") || req.Model != "fixture" || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("incorrect model request")
			http.Error(w, "invalid fixture", 400)
			return
		}
		if !req.Stream {
			fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","reasoning_content":"想法","content":"甲甲"}}]}`)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		// Independent provider frames must reach the client before the final delta.
		fmt.Fprint(w, "data: "+`{"choices":[{"delta":{"reasoning_content":"想法"}}]}`+"\n\n")
		w.(http.Flusher).Flush()
		fmt.Fprint(w, "data: "+`{"choices":[{"delta":{"content":"甲"}}]}`+"\n\n")
		w.(http.Flusher).Flush()
		select {
		case <-r.Context().Done():
			return
		case <-release:
		case <-time.After(8 * time.Second):
			t.Error("model blocked before live content was delivered")
			return
		}
		if action == "provider-error" {
			fmt.Fprint(w, "data: "+`{"error":{"message":"private fixture fault"}}`+"\n\n")
			return
		}
		fmt.Fprint(w, "data: "+`{"choices":[{"delta":{"content":"甲"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
	}))
	f.journal.Event("local-streaming-model-listening", map[string]any{"endpoint": server.URL})
	defer func() {
		unblock()
		server.Close()
		conn, err := net.DialTimeout("tcp", server.Listener.Addr().String(), time.Second)
		f.journal.Event("local-streaming-model-stopped", map[string]any{"absent": err != nil})
		if err == nil {
			conn.Close()
			t.Error("model listener survived shutdown")
		}
	}()
	svc.modelResolver = func(_ context.Context, _ *gorm.DB, tenant, id string) (model.ToolCallingChatModel, error) {
		if tenant != f.owner || id != modelID {
			return nil, errors.New("unexpected streaming model binding")
		}
		name, key := "fixture", "fixture"
		driver := models.NewMoonshotModel(map[string]string{"default": server.URL}, models.URLSuffix{Chat: "chat/completions"})
		return models.NewEinoChatModel(models.NewChatModel(driver, &name, &models.APIConfig{APIKey: &key}), nil), nil
	}
	dsl := json.RawMessage(fmt.Sprintf(`{"components":{
 "begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["source"]},
 "source":{"obj":{"component_name":%q,"params":{"model_id":%q,"user_prompt":"{{sys.query}}","max_rounds":3}},"upstream":["begin"],"downstream":["answer"]},
 "answer":{"obj":{"component_name":"Message","params":{"content":[%q]}},"upstream":["source"],"downstream":[]}
 }}`, kind, modelID, template))
	row := f.create(t, svc, f.owner, dsl, "me")
	session := agentTestID()
	key := agentSessionKey(f.owner, row.ID, session)
	f.journal.Event("reserve-live-message-session", map[string]any{"table": "usr_ai.t_ai_api4conversations", "session": session, "redis_key": key})
	if count, err := f.redisRead.Exists(t.Context(), key).Result(); err != nil || count != 0 {
		t.Fatal("session key exists")
	}
	f.keys = append(f.keys, key)
	f.exec(t, `CREATE TABLE usr_ai.t_ai_api4conversations(id varchar(32) PRIMARY KEY,dialog_id varchar(32),user_id varchar(32),source text,message jsonb,reference jsonb,dsl jsonb,round bigint DEFAULT 0,update_time bigint,update_date timestamptz, reject_updates boolean NOT NULL, CHECK (NOT reject_updates OR message='[]'::jsonb))`)
	f.exec(t, `INSERT INTO t_ai_api4conversations (id,dialog_id,user_id,source,message,reference,reject_updates) VALUES (?,?,?,'agent','[]','[]',?)`, session, row.ID, f.owner, action == "persist-error")
	checkHistory := func(committed bool, replyID string) {
		t.Helper()
		var raw []byte
		var refs, rounds int
		if err := f.read.QueryRow("SELECT message,jsonb_array_length(reference),round FROM t_ai_api4conversations WHERE id=$1 AND user_id=$2", session, f.owner).Scan(&raw, &refs, &rounds); err != nil {
			t.Fatal(err)
		}
		var messages []struct{ Role, Content, ID string }
		if err := json.Unmarshal(raw, &messages); err != nil {
			t.Fatal(err)
		}
		if committed {
			if len(messages) != 2 || messages[0].Content != "check" || messages[1].Role != "assistant" || messages[1].Content != want || messages[1].ID != replyID || refs != 1 || rounds != 1 {
				t.Fatal(messages, refs)
			}
		} else if len(messages) != 0 || refs != 0 || rounds != 0 {
			t.Fatal("unexpected partial commit", messages, refs)
		}
	}
	runID := f.reserveRun(t, svc)
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	draft := false
	events, code, err := svc.RunAgentChat(ctx, f.owner, row.ID, AgentChatRunRequest{SessionID: session, Query: "check", Buffered: action == "buffered", Release: &draft, RequireExistingSession: true})
	assertAgentSuccess(t, code, err)
	ensureAgentIntegrationRunCleanup(t, cancel, events, unblock)
	var seen []AgentRunEvent
	first := false
	var messageID string
	for event := range events {
		if messageID == "" {
			messageID = event.MessageID
		}
		if event.MessageID != messageID || event.RunID != runID || event.SessionID != session {
			t.Fatal("unstable event identity")
		}
		seen = append(seen, event)
		if !first && event.Event == "message" && event.Data["content"] == "甲" && action != "buffered" {
			first = true
			var early strings.Builder
			for _, frame := range seen {
				if frame.Event == "message" {
					early.WriteString(AgentMessageText(frame.Data))
				}
			}
			if !strings.HasSuffix(early.String(), "<think>想法</think>甲") {
				t.Fatalf("out-of-order live response %q", early.String())
			}
			select {
			case <-closed:
				t.Fatal("provider already finished")
			default:
			}
			checkHistory(false, "")
			if f.record(t, runID).Status != "running" {
				t.Fatal("response arrived after finalization")
			}
			switch action {
			case "cancel":
				if err := NewTaskService(f.db, f.redis).Cancel(t.Context(), session, f.owner); err != nil {
					t.Fatal(err)
				}
			case "disconnect":
				cancel()
			default:
				unblock()
			}
		}
	}
	if !first && action != "buffered" {
		t.Fatalf("no live delta: %+v", seen)
	}
	select {
	case <-closed:
	case <-time.After(3 * time.Second):
		t.Fatal("model request remained open")
	}
	if calls.Load() != 1 {
		t.Fatal("model retried after visible data", calls.Load())
	}
	status := "succeeded"
	switch action {
	case "cancel", "disconnect":
		status = "cancelled"
	case "provider-error", "persist-error":
		status = "failed"
	}
	if got := f.record(t, runID).Status; got != status {
		t.Fatalf("status got %s want %s", got, status)
	}
	checkHistory(status == "succeeded", messageID)
	if raw, err := json.Marshal(seen); err != nil || bytes.Contains(raw, []byte("private fixture fault")) {
		t.Fatal("unsafe emitted error")
	}
	return seen
}

func TestAgentExecutionIntegrationSessionHistory(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	ctx := t.Context()
	template, err := decodeAgentDSL(agentMessageDSL("{{sys.history}}"))
	if err != nil {
		t.Fatal(err)
	}
	template["history"] = []any{[]any{"user", "private question"}}
	template["path"] = []any{"message"}
	globals := template["globals"].(map[string]any)
	globals["sys.history"] = []any{"user: private question"}
	globals["sys.user_id"] = "private actor"
	globals["sys.conversation_turns"] = 7
	raw, err := json.Marshal(template)
	if err != nil {
		t.Fatal(err)
	}
	row := f.create(t, s, f.owner, raw, "team")
	published, code, err := s.PublishAgent(ctx, f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	reserve := func(chat AgentChatRunRequest) AgentChatRunRequest {
		t.Helper()
		chat.EnsureSessionID()
		key := agentSessionKey(f.owner, row.ID, chat.SessionID)
		f.journal.Event("reserve-chat-history", map[string]any{"table": "usr_ai.t_ai_api4conversations", "session": chat.SessionID, "key": key})
		if n, err := f.redisRead.Exists(ctx, key).Result(); err != nil || n != 0 {
			t.Fatal("occupied chat key")
		}
		f.keys = append(f.keys, key)
		return chat
	}
	first := reserve(AgentChatRunRequest{Query: "hi", Buffered: true})
	if err := f.db.AutoMigrate(&entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	run := func(chat AgentChatRunRequest, status string) []AgentRunEvent {
		t.Helper()
		runID := f.reserveRun(t, s)
		stream, code, err := s.RunAgentChat(ctx, f.owner, row.ID, chat)
		assertAgentSuccess(t, code, err)
		events := collectAgentIntegrationEvents(t, ctx, stream)
		r := f.record(t, runID)
		if r.Status != status || r.SessionID != chat.SessionID {
			t.Fatalf("status=%s events=%+v", r.Status, events)
		}
		return events
	}
	check := func(turns int) {
		t.Helper()
		var ok bool
		err := f.read.QueryRowContext(ctx, `SELECT jsonb_array_length(message)=2*$1 AND jsonb_array_length(reference)=$1
 AND jsonb_array_length(dsl->'history')=2*$1 AND jsonb_array_length(dsl#>'{globals,sys.history}')=2*$1
 AND dsl#>>'{globals,exact_id}'='9007199254740993' AND dsl#>>'{globals,sys.user_id}'=$2
 AND dsl#>>'{globals,sys.files}'='[]' AND (dsl#>>'{globals,sys.conversation_turns}')::int=$1 AND round=$1
 AND dsl#>>'{history,0,1}'='hi' AND dsl#>>'{history,1,1,content}'=message->1->>'content'
 AND name='hi' AND exp_user_id=$2 AND version_title=$3 AND ($1=1 OR message->2->>'content'='again')
 FROM t_ai_api4conversations WHERE id=$4 AND user_id=$2 AND dialog_id=$5 AND source='agent'`,
			turns, f.owner, published.Title, first.SessionID, row.ID).Scan(&ok)
		if err != nil || !ok {
			t.Fatalf("invalid session after %d turns: %v", turns, err)
		}
	}
	events := run(first, "succeeded")
	if out := agentEvent(t, events, "workflow_finished").Data["outputs"]; out != `["user: hi"]` {
		t.Fatal(out)
	}
	check(1)
	key := agentSessionKey(f.owner, row.ID, first.SessionID)
	f.journal.Event("expire-owned-chat-pointer", map[string]any{"key": key})
	if n, err := f.redisRead.Del(ctx, key).Result(); err != nil || n != 1 {
		t.Fatal(n, err)
	}
	f.exec(t, `UPDATE t_ai_api4conversations SET dsl=to_jsonb(dsl::text) WHERE id=?`, first.SessionID)
	_, code, err = s.UpdateAgent(ctx, f.owner, row.ID, &SaveAgentRequest{DSL: agentMessageDSL("replaced")})
	assertAgentSuccess(t, code, err)
	_, code, err = s.PublishAgent(ctx, f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	next := AgentChatRunRequest{SessionID: first.SessionID, Query: "again", RequireExistingSession: true}
	events = run(next, "succeeded")
	var history []string
	out := agentEvent(t, events, "workflow_finished").Data["outputs"].(string)
	if json.Unmarshal([]byte(out), &history) != nil || len(history) != 3 || history[0] != "user: hi" || !strings.Contains(history[1], "assistant: {'content':") || history[2] != "user: again" {
		t.Fatal(out)
	}
	check(2)
	other := f.create(t, s, f.owner, agentMessageDSL("other"), "team")
	for _, scope := range [][2]string{{f.team, row.ID}, {f.owner, other.ID}} {
		stream, code, err := s.RunAgentChat(ctx, scope[0], scope[1], AgentChatRunRequest{SessionID: first.SessionID, Query: "blocked"})
		if stream != nil || code != common.CodeNotFound || err == nil {
			t.Fatalf("foreign scope: %v %v", code, err)
		}
	}
	ephemeral := reserve(AgentChatRunRequest{SessionID: agentTestID(), Query: "no new row"})
	run(ephemeral, "succeeded")
	failed := reserve(AgentChatRunRequest{Query: "rollback"})
	f.exec(t, `ALTER TABLE t_ai_api4conversations ADD CONSTRAINT reject_turn CHECK(message='[]'::jsonb) NOT VALID`)
	agentEvent(t, run(failed, "failed"), "error")
	agentEvent(t, run(next, "failed"), "error")
	check(2)
	var count int
	if err := f.read.QueryRowContext(ctx, `SELECT count(*) FROM t_ai_api4conversations`).Scan(&count); err != nil || count != 1 {
		t.Fatal(count, err)
	}
	f.journal.Event("session-history-readback", map[string]any{"turns": 2, "messages": 4, "redis_expired": true, "rollback": true})
}

func TestAgentExecutionIntegrationBeginAttachments(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	factory.SetStorage(newMemoryAgentUploadStore())
	t.Cleanup(func() { factory.SetStorage(old) })
	f.journal.Event("reserve-begin-attachment-session", map[string]any{"table": "usr_ai.t_ai_api4conversations"})
	if err := f.db.AutoMigrate(&entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	dsl := func(layout string) json.RawMessage {
		return json.RawMessage(fmt.Sprintf(`{"version":1,"components":{"begin":{"obj":{"component_name":"Begin","params":{"layout_recognize":%q}},"upstream":[],"downstream":["message"]},"message":{"obj":{"component_name":"Message","params":{"text":"{{sys.files}}"}},"upstream":["begin"],"downstream":[]}},"globals":{"sys.files":["stale"]}}`, layout))
	}
	row := f.create(t, s, f.owner, dsl("Plain Text"), "team")
	files := agentUploadFileHeaders(t, string(agentAttachmentPDF("Attachment")))
	files[0].Filename = "report.pdf"
	files[0].Header.Set("Content-Type", "application/pdf")
	t.Setenv("MAX_FILE_NUM_PER_USER", "")
	raw, code, err := s.UploadFiles(t.Context(), f.team, row.ID, files)
	assertAgentSuccess(t, code, err)
	d := raw.(AgentUploadDescriptor)
	refs := []map[string]any{{"id": d.ID, "name": d.Name, "created_by": d.CreatedBy, "mime_type": d.MIMEType, "created_at": d.CreatedAt}}
	for _, tc := range []struct {
		actor, agent string
		code         common.ErrorCode
	}{{f.owner, row.ID, common.CodeNotFound}, {f.team, f.create(t, s, f.owner, dsl("restricted-provider"), "team").ID, common.CodeNotImplemented}} {
		f.reserveRun(t, s)
		stream, code, err := s.RunAgent(t.Context(), tc.actor, tc.agent, &AgentRunRequest{Query: "invalid", uploads: refs})
		if stream != nil || code != tc.code || err == nil {
			t.Fatal("invalid attachment", code, err)
		}
	}
	chat := AgentChatRunRequest{Files: refs, Query: "PDF"}
	chat.EnsureSessionID()
	key := agentSessionKey(f.team, row.ID, chat.SessionID)
	f.journal.Event("reserve-begin-attachment-key", map[string]any{"key": key, "id": chat.SessionID})
	if n, err := f.redisRead.Exists(t.Context(), key).Result(); err != nil || n != 0 {
		t.Fatal(n, err)
	}
	f.keys = append(f.keys, key)
	for i, req := range []AgentChatRunRequest{chat, {SessionID: chat.SessionID, Query: "next"}} {
		f.reserveRun(t, s)
		stream, code, err := s.RunAgentChat(t.Context(), f.team, row.ID, req)
		assertAgentSuccess(t, code, err)
		events := collectAgentIntegrationEvents(t, t.Context(), stream)
		out := agentEvent(t, events, "workflow_finished").Data["outputs"].(string)
		if i == 0 && (!strings.Contains(out, "Attachment") || strings.Contains(out, "stale")) || i == 1 && out != "[]" {
			t.Fatal(i, out)
		}
		var clear bool
		if err := f.read.QueryRowContext(t.Context(), `SELECT dsl#>'{globals,sys.files}'='[]'::jsonb FROM t_ai_api4conversations WHERE id=$1 AND user_id=$2`, chat.SessionID, f.team).Scan(&clear); err != nil || !clear {
			t.Fatal(i, err)
		}
	}
}

// The model repeatedly delegates to a local child. The real ReAct runner must
// stop after one tool round, without publishing the parent's provisional text.
type repeatedDelegate struct{ agentIntegrationModel }

func (m *repeatedDelegate) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	if len(tools) != 1 || tools[0].Name != "Agent_0" {
		return nil, errors.New("missing authorized child")
	}
	return m, nil
}

func (m *repeatedDelegate) Generate(context.Context, []*schema.Message, ...model.Option) (*schema.Message, error) {
	return schema.AssistantMessage("provisional", []schema.ToolCall{{ID: "first", Type: "function", Function: schema.FunctionCall{Name: "Agent_0", Arguments: `{"user_prompt":"inspect","reasoning":"delegate","context":"private"}`}}}), nil
}

func (m *repeatedDelegate) Stream(ctx context.Context, input []*schema.Message, opts ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	result, err := m.Generate(ctx, input, opts...)
	if err != nil {
		return nil, err
	}
	return schema.StreamReaderFromArray([]*schema.Message{result}), nil
}

func exerciseAgentException(t *testing.T, f *agentExecutionFixture, primary string) {
	t.Helper()
	for _, tc := range []struct {
		name, method, answer string
		success              bool
	}{{"success", "goto", "controlled model output", true}, {"goto", "goto", "recovered", false}, {"comment", "comment", "default reply", false}, {"unhandled", "", "", false}} {
		t.Run(tc.name, func(t *testing.T) {
			s := f.service()
			var calls atomic.Int32
			s.modelResolver = func(_ context.Context, _ *gorm.DB, tenant, ref string) (model.ToolCallingChatModel, error) {
				if tenant != f.owner || ref != primary {
					return nil, errors.New("invalid model identity")
				}
				if calls.Add(1) == 1 && !tc.success {
					return &repeatedDelegate{}, nil
				}
				return &agentIntegrationModel{}, nil
			}
			targets, other := "[]", ""
			if tc.method == "goto" {
				targets = `["failure"]`
				other = `,"failure":{"obj":{"component_name":"Message","params":{"content":["recovered"]}},"upstream":["a"],"downstream":[]}`
			}
			graph := json.RawMessage(fmt.Sprintf(`{"version":1,"components":{
     "begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["a"]},
     "a":{"obj":{"component_name":"Agent","params":{"llm_id":%q,"user_prompt":"inspect","max_rounds":1,"exception_method":%q,"exception_goto":%s,"exception_default_value":"default reply","tools":[{"component_name":"Agent","name":"Agent","params":{"llm_id":%q}}]}},"upstream":["begin"],"downstream":["normal"]},
     "normal":{"obj":{"component_name":"Message","params":{"content":["{a@content}"]}},"upstream":["a"],"downstream":[]}%s}}`, primary, tc.method, targets, primary, other))
			row := f.create(t, s, f.owner, graph, "me")
			runID := f.reserveRun(t, s)
			events := f.run(t, s, f.owner, row.ID, &AgentRunRequest{Query: "ask"})
			var content strings.Builder
			counts := map[string]int{}
			for _, e := range events {
				counts[e.Event]++
				if e.Event == "message" {
					content.WriteString(AgentMessageText(e.Data))
				}
			}
			status := f.record(t, runID).Status
			if tc.success && calls.Load() != 1 || !tc.success && calls.Load() != 2 {
				t.Fatalf("model calls=%d events=%v", calls.Load(), counts)
			}
			if tc.answer == "" {
				if status != "failed" || counts["error"] != 1 || counts["workflow_finished"]+counts["message_end"] != 0 {
					t.Fatal(status, counts)
				}
			} else if status != "succeeded" || content.String() != tc.answer || counts["message_end"] != 1 || counts["workflow_finished"] != 1 || counts["error"] != 0 {
				t.Fatal(status, content.String(), counts)
			}
		})
	}
}

func TestAgentExecutionIntegrationExplicitSession(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	ctx := t.Context()
	row := f.create(t, s, f.owner, agentMessageDSL("pinned"), "team")
	if err := f.db.AutoMigrate(&entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	_, code, err := s.PublishAgent(ctx, f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	session, code, err := s.CreateAgentSession(ctx, f.owner, row.ID, CreateAgentSessionRequest{Name: "stay here", Release: true})
	assertAgentSuccess(t, code, err)
	id := session["id"].(string)
	key := agentSessionKey(f.owner, row.ID, id)
	f.journal.Event("reserve-explicit-chat", map[string]any{"session": id, "key": key})
	if n, err := f.redisRead.Exists(ctx, key).Result(); err != nil || n != 0 {
		t.Fatal("occupied session key")
	}
	f.keys = append(f.keys, key)
	_, code, err = s.UpdateAgent(ctx, f.owner, row.ID, &SaveAgentRequest{DSL: agentMessageDSL("replacement")})
	assertAgentSuccess(t, code, err)
	_, code, err = s.PublishAgent(ctx, f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	for i, query := range []string{"first", "next"} {
		runID := f.reserveRun(t, s)
		events, code, err := s.RunAgentChat(ctx, f.owner, row.ID, AgentChatRunRequest{SessionID: id, Query: query, RequireExistingSession: true})
		assertAgentSuccess(t, code, err)
		stream := collectAgentIntegrationEvents(t, ctx, events)
		if out := agentEvent(t, stream, "workflow_finished").Data["outputs"]; out != "pinned" || f.record(t, runID).Status != "succeeded" {
			t.Fatal("snapshot changed", out)
		}
		var ok bool
		err = f.read.QueryRowContext(ctx, `SELECT name='stay here' AND exp_user_id=user_id AND user_id=$2 AND source='agent'
			AND jsonb_array_length(message)=1+2*$3 AND message->-1->>'content'='pinned' AND round=$3
			FROM t_ai_api4conversations WHERE id=$1`, id, f.owner, i+1).Scan(&ok)
		if err != nil || !ok {
			t.Fatal("turn readback", i, err)
		}
	}
}

func TestAgentExecutionIntegrationSessionName(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	ctx := t.Context()
	row := f.create(t, s, f.owner, agentMessageDSL("ok"), "team")
	if err := f.db.AutoMigrate(&entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	title := strings.Repeat("问", 249) + "😃"
	for _, tt := range []struct {
		query  string
		inputs map[string]any
		want   string
	}{{title + "尾", nil, title}, {"", nil, ""}, {"", map[string]any{"private_field": "not in title"}, ""}} {
		chat := AgentChatRunRequest{Query: tt.query, Inputs: tt.inputs}
		chat.EnsureSessionID()
		key := agentSessionKey(f.owner, row.ID, chat.SessionID)
		f.journal.Event("reserve-session-name", map[string]any{"session": chat.SessionID, "key": key})
		if n, err := f.redisRead.Exists(ctx, key).Result(); err != nil || n != 0 {
			t.Fatal("occupied session key")
		}
		f.keys = append(f.keys, key)
		runID := f.reserveRun(t, s)
		events, code, err := s.RunAgentChat(ctx, f.owner, row.ID, chat)
		assertAgentSuccess(t, code, err)
		collectAgentIntegrationEvents(t, ctx, events)
		if f.record(t, runID).Status != "succeeded" {
			t.Fatal("session name run failed")
		}
		var ok bool
		err = f.read.QueryRowContext(ctx, `SELECT name=$1 AND exp_user_id=$2 AND user_id=$2 AND source='agent' AND round=1 FROM t_ai_api4conversations WHERE id=$3`, tt.want, f.owner, chat.SessionID).Scan(&ok)
		if err != nil || !ok {
			t.Fatal("title readback", err)
		}
	}
}

func TestAgentExecutionIntegrationSessionLeaseReplacement(t *testing.T) {
	f := newAgentExecutionFixture(t)
	svc := f.service()
	row := f.create(t, svc, f.owner, agentWaitingDSL(), "team")
	ctx := t.Context()
	session := "external-contact@" + agentTestID()
	alias := activeAgentSessionKey(session)
	keys := []string{agentSessionKey(f.owner, row.ID, session), alias}
	f.journal.Event("reserve-exact-agent-lease", map[string]any{"keys": keys})
	if n, err := f.redisRead.Exists(ctx, keys...).Result(); err != nil || n != 0 {
		t.Fatalf("session reservation: %d %v", n, err)
	}
	f.keys = append(f.keys, keys...)
	first, second := f.reserveRun(t, svc), f.reserveRun(t, svc)
	for _, id := range []string{first, second} {
		if err := f.redis.Set(ctx, agentRecordKey(id)+":lock", id, time.Minute).Err(); err != nil {
			t.Fatal(err)
		}
	}
	record := &agentExecutionRecord{ActorID: f.owner, TenantID: f.owner, CanvasID: row.ID, SessionID: session, Status: "running", DSL: agentWaitingDSL()}
	if err := claimAgentTurn(ctx, f.redis, first, first, record, &AgentRunRequest{sessionID: session}); err != nil {
		t.Fatal(err)
	}
	next := &AgentRunRequest{sessionID: session, previousRun: first}
	if err := claimAgentTurn(ctx, f.redisRead, second, second, record, next); !errors.Is(err, redis.TxFailedErr) {
		t.Fatalf("accepted competing claim: %v", err)
	}
	// Simulate expiration of the public lease before a delayed callback from
	// the first run. Its own token is still valid but its session is not.
	if err := f.redisRead.Del(ctx, alias).Err(); err != nil {
		t.Fatal(err)
	}
	if err := claimAgentTurn(ctx, f.redisRead, second, second, record, next); err != nil {
		t.Fatal(err)
	}
	if _, err := finalizeAgentExecution(ctx, f.redis, first, first, record); err == nil {
		t.Fatal("stale completion superseded the new turn")
	}
	tasks := NewTaskService(f.db, f.redis)
	if err := tasks.cancelAgentTurn(ctx, f.owner, session, first); err != nil {
		t.Fatal(err)
	}
	if err := tasks.CancelAgentSession(ctx, session, f.team); !errors.Is(err, ErrTaskForbidden) {
		t.Fatalf("foreign actor: %v", err)
	}
	if got, err := f.redisRead.Get(ctx, alias).Result(); err != nil || got != second {
		t.Fatalf("active lease: %q %v", got, err)
	}
	if n, err := f.redisRead.Exists(ctx, agentRecordKey(first)+":cancel", agentRecordKey(second)+":cancel").Result(); err != nil || n != 0 {
		t.Fatal("stale or foreign request set a cancellation marker")
	}
	if err := tasks.CancelAgentSession(ctx, session, f.owner); err != nil {
		t.Fatal(err)
	}
	record.Status = "succeeded"
	if got, err := finalizeAgentExecution(ctx, f.redisRead, second, second, record); err != nil || got != "cancelled" {
		t.Fatalf("owner cancellation: %q %v", got, err)
	}
	if err := tasks.CancelAgentSession(ctx, session, f.owner); !errors.Is(err, ErrInvalidTaskID) {
		t.Fatalf("terminal alias retained: %v", err)
	}
	if got, err := f.redisRead.Get(ctx, keys[0]).Result(); err != nil || got != second {
		t.Fatalf("chat pointer: %q %v", got, err)
	}
}

type queritEndpoint struct{ host string }

func (q queritEndpoint) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.String() != "https://api.querit.ai/v1/search" {
		return nil, errors.New("unexpected Querit endpoint")
	}
	local := req.Clone(req.Context())
	local.URL.Host, local.URL.Scheme, local.Host = q.host, "http", q.host
	return http.DefaultTransport.RoundTrip(local)
}

type queritDelegate struct{ agentIntegrationModel }

func (m *queritDelegate) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	if len(tools) != 1 || tools[0].Name != "querit_search" {
		return nil, errors.New("missing Querit tool")
	}
	return m, nil
}

func (m *queritDelegate) Generate(_ context.Context, msgs []*schema.Message, _ ...model.Option) (*schema.Message, error) {
	last := msgs[len(msgs)-1]
	if last.Role != schema.Tool {
		return schema.AssistantMessage("", []schema.ToolCall{{ID: "search", Type: "function", Function: schema.FunctionCall{Name: "querit_search", Arguments: `{"query":"find report","api_key":"untrusted"}`}}}), nil
	}
	if last.ToolCallID != "search" || !strings.Contains(last.Content, "reference text") || strings.Contains(last.Content, "internal-only") {
		return nil, errors.New("unexpected model context")
	}
	return schema.AssistantMessage("sourced", nil), nil
}

func (m *queritDelegate) Stream(ctx context.Context, input []*schema.Message, opts ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	result, err := m.Generate(ctx, input, opts...)
	if err != nil {
		return nil, err
	}
	return schema.StreamReaderFromArray([]*schema.Message{result}), nil
}

func TestAgentExecutionIntegrationQuerit(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	original := s.modelResolver
	s.modelResolver = func(ctx context.Context, db *gorm.DB, tenant, id string) (model.ToolCallingChatModel, error) {
		if _, err := original(ctx, db, tenant, id); err != nil {
			return nil, err
		}
		return &queritDelegate{}, nil
	}
	t.Setenv("QUERIT_API_KEY", "configured-secret")
	var calls atomic.Int32
	server := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body map[string]any
		if r.Method != http.MethodPost || r.URL.Path != "/v1/search" || r.Header.Get("Authorization") != "Bearer configured-secret" || json.NewDecoder(r.Body).Decode(&body) != nil || body["query"] != "find report" || body["count"] != float64(2) {
			t.Error("invalid Querit request")
		}
		_, _ = w.Write([]byte(`{"results":{"result":[{"title":"Report","url":"https://example.org/report","snippet":"reference text"}]},"trace":"internal-only"}`))
	}))
	ctx := agenttool.WithQueritHTTPHelper(t.Context(), agenttool.NewHTTPHelper().WithClient(&http.Client{Transport: queritEndpoint{server.Listener.Addr().String()}}))
	graph := json.RawMessage(`{"version":1,"components":{
 "begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["a"]},
 "a":{"obj":{"component_name":"Agent","params":{"llm_id":9007199254740993,"user_prompt":"{sys.query}","max_rounds":1,"tools":[{"component_name":"QueritSearch","params":{"count":2}}]}},"upstream":["begin"],"downstream":["answer"]},
 "answer":{"obj":{"component_name":"Message","params":{"content":["{a@content}"]}},"upstream":["a"],"downstream":[]}}}`)
	row := f.create(t, s, f.owner, graph, "team")
	for _, actor := range []string{f.invited, f.revoked, f.disabled} {
		_, code, err := s.RunAgent(ctx, actor, row.ID, &AgentRunRequest{Query: "find report"})
		assertAgentDenied(t, code, err)
	}
	if f.modelCalls.Load() != 0 || calls.Load() != 0 {
		t.Fatal("unauthorized request reached the model or search service")
	}
	sid := agentTestID()
	key := agentSessionKey(f.team, row.ID, sid)
	f.journal.Event("reserve-agent-search-session", map[string]any{"table": "usr_ai.t_ai_api4conversations", "id": sid, "redis_key": key})
	if count, err := f.redisRead.Exists(t.Context(), key).Result(); err != nil || count != 0 {
		t.Fatal("session key must be absent before test")
	}
	f.keys = append(f.keys, key)
	f.exec(t, `CREATE TABLE usr_ai.t_ai_api4conversations(id varchar(32) PRIMARY KEY,dialog_id varchar(32),user_id varchar(32),source text,message jsonb,reference jsonb,dsl jsonb,round bigint DEFAULT 0,update_time bigint,update_date timestamptz)`)
	f.exec(t, `INSERT INTO t_ai_api4conversations (id,dialog_id,user_id,source,message,reference) VALUES (?, ?, ?, 'agent','[]','[]')`, sid, row.ID, f.team)
	run := f.reserveRun(t, s)
	events := f.runWithContext(t, ctx, s, f.team, row.ID, &AgentRunRequest{Query: "find report", sessionID: sid})
	if status := f.record(t, run).Status; status != "succeeded" || calls.Load() != 1 {
		t.Fatalf("run: %s, search calls: %d, model resolutions: %d", status, calls.Load(), f.modelCalls.Load())
	}
	encoded, err := json.Marshal(events)
	if err != nil || bytes.Contains(encoded, []byte("configured-secret")) || bytes.Contains(encoded, []byte("internal-only")) {
		t.Fatal("private search fields in agent events")
	}
	message := agentEvent(t, events, "message_end").MessageID
	index, logs := agentLogIndex(row.ID, message), agentLogKey(run, message)
	for _, key := range []string{index, logs} {
		if ttl, err := f.redisRead.TTL(ctx, key).Result(); err != nil || ttl <= 0 || ttl > 10*time.Minute {
			t.Fatalf("missing or unbounded tool log: %v %v", ttl, err)
		}
	}
	if task, err := f.redisRead.Get(ctx, index).Result(); err != nil || task != fmt.Sprintf("%q", run) {
		t.Fatal("log index did not match the executing run")
	}
	raw, err := f.redisRead.Get(ctx, logs).Bytes()
	if err != nil || !bytes.Contains(raw, []byte("find report")) || !bytes.Contains(raw, []byte("reference text")) || bytes.Contains(raw, []byte("configured-secret")) || bytes.Contains(raw, []byte("internal-only")) {
		t.Fatalf("invalid tool log: %v", err)
	}
	private, code, err := s.GetAgentLogs(ctx, f.owner, row.ID, message)
	if err != nil || code != common.CodeSuccess || !bytes.Equal(private.(json.RawMessage), raw) {
		t.Fatalf("private log: %v %v", code, err)
	}
	if _, code, err := s.GetAgentLogs(ctx, f.team, row.ID, message); err == nil || code == common.CodeSuccess {
		t.Fatal("TEAM access disclosed builder diagnostics")
	}
	visible, code, err := readAgentLogs(ctx, s.runClient, row.ID, message, true)
	if err != nil || code != common.CodeSuccess {
		t.Fatalf("public log: %v %v", code, err)
	}
	steps := visible.([]agentLogStep[publicAgentCall])
	if len(steps) != 1 || steps[0].ComponentID != "a" || len(steps[0].Trace) != 1 || steps[0].Trace[0].ToolName != "querit_search" || steps[0].Trace[0].ElapsedTime == nil {
		t.Fatalf("wrong tool timeline: %+v", steps)
	}
	public, _ := json.Marshal(visible)
	if bytes.Contains(public, []byte("report")) || bytes.Contains(public, []byte("untrusted")) || bytes.Contains(public, []byte("reference text")) {
		t.Fatal("private tool data reached shared timeline")
	}
	end := agentEvent(t, events, "message_end").Data
	ref, ok := end["reference"].(map[string]any)
	if !ok || ref["total"] != 1 {
		t.Fatal("missing search reference")
	}
	var content, source string
	var total int
	err = f.read.QueryRowContext(t.Context(), `SELECT message->1->>'content',reference->0->'chunks'->0->>'url',(reference->0->>'total')::int FROM t_ai_api4conversations WHERE id=$1 AND user_id=$2 AND dialog_id=$3`, sid, f.team, row.ID).Scan(&content, &source, &total)
	if err != nil || content != "sourced" || source != "https://example.org/report" || total != 1 {
		t.Fatalf("session readback: %q %q %d err=%v", content, source, total, err)
	}
	f.journal.Event("agent-querit-readback", map[string]any{"references": total, "requests": calls.Load()})
}

func TestAgentLogConcurrentCallsAndCancellation(t *testing.T) {
	f := newAgentExecutionFixture(t)
	ctx := t.Context()
	client := f.service().runClient
	id, run := agentTestID(), agentTestID()
	a := &agentToolLog{client: f.redis, canvasID: id, runID: run, messageID: agentTestID()}
	b := &agentToolLog{client: f.redis, canvasID: id, runID: run, messageID: agentTestID()}
	var calls sync.WaitGroup
	for _, writer := range []*agentToolLog{a, b} {
		for n := range 8 {
			calls.Add(1)
			go func() {
				defer calls.Done()
				writer.record(ctx, "agent", component.AgentToolInvocation{Path: "agent", ToolName: fmt.Sprintf("lookup-%d", n), Result: writer.messageID})
			}()
		}
	}
	calls.Wait()
	for _, writer := range []*agentToolLog{a, b} {
		raw, code, err := readAgentLogs(ctx, client, id, writer.messageID, false)
		if err != nil || code != common.CodeSuccess {
			t.Fatal("missing log", code, err)
		}
		var steps []agentLogStep[component.AgentToolInvocation]
		if err := json.Unmarshal(raw.(json.RawMessage), &steps); err != nil || len(steps) != 1 || len(steps[0].Trace) != 8 {
			t.Fatal("concurrent calls lost", err)
		}
		seen := map[string]bool{}
		for _, call := range steps[0].Trace {
			if seen[call.ToolName] || call.Result != writer.messageID {
				t.Fatal("wrong message or duplicate call")
			}
			seen[call.ToolName] = true
		}
	}
	a.close(true)
	a.record(ctx, "agent", component.AgentToolInvocation{Path: "late", ToolName: "late"})
	if n, err := f.redisRead.Exists(ctx, agentLogKey(run, a.messageID), agentLogIndex(id, a.messageID)).Result(); err != nil || n != 0 {
		t.Fatal("cancelled run retained logs")
	}
	b.close(false)
	key := agentLogKey(run, b.messageID)
	if ok, err := f.redis.PExpire(ctx, key, time.Millisecond).Result(); err != nil || !ok {
		t.Fatal("missing successful tool log")
	}
	time.Sleep(15 * time.Millisecond)
	empty, code, err := readAgentLogs(ctx, client, id, b.messageID, false)
	if err != nil || code != common.CodeSuccess || len(empty.(map[string]any)) > 0 {
		t.Fatal("expired trace must be empty", code, err)
	}
}
