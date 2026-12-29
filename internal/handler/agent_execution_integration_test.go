//go:build integration

package handler_test

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"github.com/spf13/viper"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/agent/audio"
	"multirag/internal/common"
	"multirag/internal/dao"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/router"
	serverconfig "multirag/internal/server/config"

	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

type agentAudioProbe struct{ calls atomic.Int32 }

func (a *agentAudioProbe) Synthesize(_ context.Context, _ audio.SynthesizeRequest) (*audio.SynthesizeResponse, error) {
	a.calls.Add(1)
	return &audio.SynthesizeResponse{Audio: []byte("sample"), MediaType: "audio/mpeg"}, nil
}

// The hook reserves every exact key before the actual public service writes it.
// It never deletes shared Redis keys and does not replace business commands.
type agentWireRunJournal interface {
	Event(string, map[string]any)
}

type agentWireRedisReader interface {
	Exists(context.Context, ...string) *redis.IntCmd
}

type agentWireRedisJournal struct {
	mu   sync.Mutex
	j    agentWireRunJournal
	read agentWireRedisReader
	keys map[string]bool
}

func (h *agentWireRedisJournal) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h *agentWireRedisJournal) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}
func (h *agentWireRedisJournal) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		if cmd.Name() == "get" && len(cmd.Args()) == 2 {
			key, _ := cmd.Args()[1].(string)
			if matched, _ := regexp.MatchString("^(agent:chat:|agent-runtime-session:v1:)[0-9a-f]{64}$", key); matched {
				h.mu.Lock()
				if !h.keys[key] {
					count, err := h.read.Exists(ctx, key).Result()
					if err != nil || count != 0 {
						h.mu.Unlock()
						return fmt.Errorf("unowned agent session key")
					}
					h.j.Event("reserve-public-agent-chat-session", map[string]any{"key": key})
					h.keys[key] = true
				}
				h.mu.Unlock()
			}
		}
		if key, claims := agentWireLockClaim(cmd); claims {
			if strings.HasPrefix(key, "agent:execution:") && strings.HasSuffix(key, ":lock") {
				id := strings.TrimSuffix(strings.TrimPrefix(key, "agent:execution:"), ":lock")
				if !regexp.MustCompile(`^[0-9a-f]{32}$`).MatchString(id) {
					return fmt.Errorf("unexpected agent key")
				}
				h.mu.Lock()
				if !h.keys[key] {
					keys := agentWireRunKeys(id)
					h.j.Event("reserve-public-agent-run-before-redis-write", map[string]any{"run_id": id, "keys": keys})
					count, err := h.read.Exists(ctx, keys...).Result()
					if err != nil || count != 0 {
						h.mu.Unlock()
						return fmt.Errorf("owned public run key precondition failed")
					}
					for _, k := range keys {
						h.keys[k] = true
					}
				}
				h.mu.Unlock()
			}
		}
		return next(ctx, cmd)
	}
}

// This drives real HTTP/SSE, SQL and Redis. Principal middleware is a fixture;
// Router.Setup JWT/API-token authentication is a separate integration concern.
func TestAgentExecutionHTTPPostgresRedis(t *testing.T) {
	if os.Getenv("REQUIRE_SERVICES") != "1" || os.Getenv("MULTIRAG_AGENT_EXECUTION_CONFIG") == "" {
		t.Fatal("registered scratch config and REQUIRE_SERVICES=1 required")
	}
	j := testsupport.NewCase(t)
	v := viper.New()
	v.SetConfigFile(filepath.Join("..", "..", "configs", "service_conf.yaml"))
	if v.ReadInConfig() != nil {
		t.Fatal("base config required")
	}
	v.SetConfigFile(os.Getenv("MULTIRAG_AGENT_EXECUTION_CONFIG"))
	if v.MergeInConfig() != nil {
		t.Fatal("private overlay required")
	}
	pg := serverconfig.DatabaseConfig{Driver: "postgres", Host: v.GetString("postgresql.host"), Port: v.GetInt("postgresql.port"), Username: v.GetString("postgresql.user"), Password: v.GetString("postgresql.password"), Database: "postgres", Schema: "public"}
	rc := serverconfig.RedisConfig{Host: v.GetString("redis.host"), Port: v.GetInt("redis.port"), Password: v.GetString("redis.password"), DB: v.GetInt("redis.db")}
	if host, port, err := net.SplitHostPort(rc.Host); err == nil {
		rc.Host = host
		if _, err := fmt.Sscan(port, &rc.Port); err != nil {
			t.Fatal("invalid Redis endpoint")
		}
	}
	if rc.Port == 0 {
		rc.Port = 6379
	}
	if ip := net.ParseIP(pg.Host); ip == nil || !ip.IsLoopback() {
		t.Fatal("loopback PostgreSQL required")
	}
	if ip := net.ParseIP(rc.Host); ip == nil || !ip.IsLoopback() {
		t.Fatal("loopback Redis required")
	}
	name := "multirag_after22_a_wire_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	j.Event("reserve-public-agent-database-before-create", map[string]any{"database": name, "schema": "public", "tables": []string{"t_ai_users", "t_ai_tenants", "t_ai_user_tenants", "t_ai_user_canvases", "t_ai_user_canvas_version", "t_ai_api4conversations"}, "sql_endpoint": net.JoinHostPort(pg.Host, fmt.Sprint(pg.Port)), "redis_endpoint": net.JoinHostPort(rc.Host, fmt.Sprint(rc.Port)), "redis_db": rc.DB})
	dsn, err := dao.PostgresDSN(pg)
	if err != nil {
		t.Fatal("admin config invalid")
	}
	admin, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("admin connection failed")
	}
	t.Cleanup(func() { admin.Close() })
	ready, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	if admin.PingContext(ready) != nil {
		t.Fatal("required PostgreSQL unavailable")
	}
	var exists bool
	if err := admin.QueryRowContext(ready, "SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname=$1)", name).Scan(&exists); err != nil || exists {
		t.Fatal("scratch database precondition")
	}
	t.Cleanup(func() {
		ctx, done := context.WithTimeout(context.Background(), 10*time.Second)
		defer done()
		_, drop := admin.ExecContext(ctx, `DROP DATABASE IF EXISTS "`+name+`" WITH (FORCE)`)
		read := admin.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname=$1)", name).Scan(&exists)
		j.Event("public-agent-database-cleanup-readback", map[string]any{"database": name, "absent": drop == nil && read == nil && !exists})
		if drop != nil || read != nil || exists {
			t.Error("scratch database survived")
		}
	})
	if _, err := admin.ExecContext(ready, `CREATE DATABASE "`+name+`"`); err != nil {
		t.Fatal("create scratch database failed")
	}
	pg.Database = name
	dsn, err = dao.PostgresDSN(pg)
	if err != nil {
		t.Fatal("scratch config invalid")
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("scratch connect failed")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	read, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { read.Close() })
	if err := db.AutoMigrate(&entity.Task{}, &entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.UserCanvas{}, &entity.UserCanvasVersion{}, &entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	before := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = before })
	owner := "owner"
	j.Event("reserve-public-agent-owner-before-insert", map[string]any{"user_id": owner, "tenant_id": owner})
	if err := db.Create(&entity.User{ID: owner, Nickname: owner, Email: "wire@example.invalid"}).Error; err != nil {
		t.Fatal(err)
	}
	status := "1"
	if err := db.Create(&entity.Tenant{ID: owner, Status: &status}).Error; err != nil {
		t.Fatal(err)
	}
	if err := redisengine.InitWithConfig(t.Context(), rc); err != nil {
		t.Fatal("required Redis unavailable")
	}
	client := redisengine.Get().GetClient()
	t.Cleanup(func() { redisengine.Close() })
	redisRead := redis.NewClient(&redis.Options{Addr: net.JoinHostPort(rc.Host, fmt.Sprint(rc.Port)), Password: rc.Password, DB: rc.DB})
	t.Cleanup(func() { redisRead.Close() })
	hook := &agentWireRedisJournal{j: j, read: redisRead, keys: map[string]bool{}}
	client.AddHook(hook)
	t.Cleanup(func() {
		hook.mu.Lock()
		keys := []string{}
		for key := range hook.keys {
			keys = append(keys, key)
		}
		hook.mu.Unlock()
		sort.Strings(keys)
		if len(keys) == 0 {
			t.Error("public HTTP run did not register any Redis run keys")
		}
		ctx, done := context.WithTimeout(context.Background(), 5*time.Second)
		defer done()
		if len(keys) > 0 {
			if client.Del(ctx, keys...).Err() != nil {
				t.Error("owned Redis cleanup failed")
			}
			n, err := redisRead.Exists(ctx, keys...).Result()
			j.Event("public-agent-redis-cleanup-readback", map[string]any{"keys": keys, "absent": err == nil && n == 0})
			if err != nil || n != 0 {
				t.Error("owned Redis keys survived")
			}
		}
	})
	gin.SetMode(gin.TestMode)
	engine := gin.New()
	engine.Use(func(c *gin.Context) {
		if c.GetHeader("X-Test-Actor") == owner {
			c.Set("user", &entity.User{ID: owner})
		}
		c.Next()
	})
	svc := service.NewAgentService()
	router.RegisterAgentExecutionRoutes(engine.Group("/api/v1"), handler.NewAgentHandler(svc))
	engine.POST("/api/v1/tasks/:task_id/cancel", handler.NewTaskHandler(service.NewTaskService(db, redisRead)).Cancel)
	engine.POST("/api/v1/agentbots/:agent_id/completions", handler.NewBotHandler(service.NewBotService(svc, nil)).AgentbotCompletion)
	web := testsupport.NewHTTP(t, engine)
	request := func(method, path, body string) (int, []byte) {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), method, web.URL+"/api/v1"+path, bytes.NewBufferString(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("X-Test-Actor", owner)
		req.Header.Set("Content-Type", "application/json")
		resp, err := web.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
		if err != nil {
			t.Fatal(err)
		}
		return resp.StatusCode, raw
	}
	dsl := `{"components":{"begin":{"obj":{"component_name":"Begin","params":{}},"downstream":["message"],"upstream":[]},"message":{"obj":{"component_name":"Message","params":{"text":"Echo {{sys.query}}"}},"downstream":[],"upstream":["begin"]}}}`
	j.Event("reserve-public-agent-create-in-owned-table", map[string]any{"database": name, "table": "t_ai_user_canvases", "owner_id": owner})
	_, raw := request("POST", "/agents", `{"title":"wire","dsl":`+dsl+`}`)
	var created struct {
		Code common.ErrorCode `json:"code"`
		Data struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if json.Unmarshal(raw, &created) != nil || created.Code != common.CodeSuccess || created.Data.ID == "" {
		t.Fatalf("create HTTP: %s", raw)
	}
	id := created.Data.ID
	var stored, storedDSL string
	if err := read.QueryRow("SELECT title, dsl::text FROM t_ai_user_canvases WHERE id=$1 AND user_id=$2", id, owner).Scan(&stored, &storedDSL); err != nil || stored != "wire" || !strings.Contains(storedDSL, "Echo") {
		t.Fatal("independent HTTP create readback", err)
	}
	_, raw = request("PUT", "/agents/"+id, `{"description":"metadata only"}`)
	if !bytes.Contains(raw, []byte(`"code":0`)) {
		t.Fatalf("update metadata: %s", raw)
	}
	var preserved bool
	if err := read.QueryRow("SELECT dsl::jsonb = $1::jsonb AND description = $2 FROM t_ai_user_canvases WHERE id = $3", storedDSL, "metadata only", id).Scan(&preserved); err != nil || !preserved {
		t.Fatal("metadata update changed the stored workflow", err)
	}
	_, raw = request("POST", "/agents/"+id+"/run?user_input=wire", "")
	if !bytes.HasSuffix(raw, []byte("data:[DONE]\n\n")) || bytes.Count(raw, []byte("[DONE]")) != 1 {
		t.Fatalf("invalid run terminator: %s", raw)
	}
	var runID string
	messages, finished := 0, false
	for _, line := range strings.Split(string(raw), "\n") {
		if !strings.HasPrefix(line, "data: ") {
			continue
		}
		var event service.AgentRunEvent
		if json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &event) != nil {
			t.Fatal("invalid SSE")
		}
		if event.RunID == "" || !regexp.MustCompile(`^[0-9a-f]{32}$`).MatchString(event.RunID) {
			t.Fatal("invalid SSE run identity")
		}
		if runID == "" {
			runID = event.RunID
			j.Event("public-agent-http-run-observed", map[string]any{"canvas_id": id, "run_id": runID, "database": name, "owner_id": owner})
		} else if runID != event.RunID {
			t.Fatal("SSE run identity changed")
		}
		if event.Event == "message" {
			messages++
			if event.Data["content"] != "Echo wire" {
				t.Fatal(event)
			}
		}
		if event.Event == "workflow_finished" {
			finished = true
		}
		if event.Event == "error" {
			t.Fatal(event)
		}
	}
	if runID == "" || messages != 1 || !finished {
		t.Fatalf("real HTTP SSE missing output: %s", raw)
	}
	registered, err := hook.registeredRunKeys(runID)
	if err != nil {
		t.Fatal(err)
	}
	j.Event("public-agent-http-run-reservations-verified", map[string]any{"canvas_id": id, "run_id": runID, "keys": registered})
	persisted, err := redisRead.Get(t.Context(), "agent:execution:"+runID).Bytes()
	if err != nil {
		t.Fatal(err)
	}
	var record struct {
		Status   string `json:"status"`
		ActorID  string `json:"actor_id"`
		CanvasID string `json:"canvas_id"`
	}
	if json.Unmarshal(persisted, &record) != nil || record.Status != "succeeded" || record.ActorID != owner || record.CanvasID != id {
		t.Fatal("independent HTTP Redis readback")
	}
	if n, err := redisRead.Exists(t.Context(), "agent:cp:"+runID, "agent:execution:"+runID+":lock").Result(); err != nil || n != 0 {
		t.Fatal("HTTP terminal resources survived")
	}
	_, raw = request("POST", "/agents/"+id+"/run?session_id=python-session", `{}`)
	var rejected struct {
		Code common.ErrorCode `json:"code"`
	}
	if json.Unmarshal(raw, &rejected) != nil || rejected.Code != common.CodeArgumentError {
		t.Fatalf("imported session id: %s", raw)
	}
	t.Run("session keyword search", func(t *testing.T) {
		for index, content := range []string{"中文😃 50%_off", `\u4E2D\u6587\ud83d\ude03 50aboff`} {
			sid := utility.GenerateUUID()
			j.Event("reserve-agent-search-row", map[string]any{"session_id": sid, "agent_id": id})
			if _, err := pool.ExecContext(t.Context(), `INSERT INTO t_ai_api4conversations(id,dialog_id,user_id,source,message,reference,name) VALUES ($1,$2,$3,'agent',jsonb_build_array($4::text),'[]',$5)`, sid, id, owner, "private-marker "+content, []string{"标题中文😃 50%_off", "中文😃 50aboff"}[index]); err != nil {
				t.Fatal(err)
			}
		}
		for keyword, want := range map[string]int64{"private-marker": 0, "标题": 1, "中文": 2, "中文😃": 2, "50%_OFF": 1, "%": 1, "_": 1, "没有": 0} {
			total, records, err := dao.NewChatSessionDAO().ListAgentSessions(t.Context(), dao.DB, dao.ListAgentSessionsParams{AgentID: id, UserID: owner, Page: 1, PageSize: 100, OrderBy: "id", Keywords: keyword})
			if err != nil || int64(len(records)) != want || total != want {
				t.Fatalf("keyword %q records=%d total=%d want=%d err=%v", keyword, len(records), total, want, err)
			}
		}
	})
	t.Run("Agent JSON completion with implicit and explicit nonstream", func(t *testing.T) {
		for _, field := range []string{"", `,"stream":false`} {
			status, raw := request("POST", "/agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"query":"fresh"%s}`, id, field))
			var reply struct {
				Code int
				Data service.AgentRunEvent
			}
			if status != 200 || json.Unmarshal(raw, &reply) != nil || reply.Code != 0 || reply.Data.Event != "message_end" || reply.Data.Data["content"] != "Echo fresh" || reply.Data.Data["usage"] == nil || reply.Data.MessageID == "" || reply.Data.SessionID == "" || reply.Data.TaskID == "" || reply.Data.CreatedAt == 0 {
				t.Fatalf("agent JSON completion %d %s", status, raw)
			}
		}
	})
	t.Run("audio output policy for the workbench", func(t *testing.T) {
		probe := &agentAudioProbe{}
		previous := audio.GetSynthesizer()
		audio.SetSynthesizer(probe)
		t.Cleanup(func() { audio.SetSynthesizer(previous) })
		j.Event("reserve-audio-canvas-in-owned-table", map[string]any{"database": name, "table": "t_ai_user_canvases", "owner_id": owner})
		audioDSL := strings.Replace(dsl, `"text":"Echo`, `"auto_play":true,"text":"Echo`, 1)
		_, raw := request("POST", "/agents", `{"title":"audio","dsl":`+audioDSL+`}`)
		var canvas struct {
			Code common.ErrorCode
			Data struct{ ID string }
		}
		if json.Unmarshal(raw, &canvas) != nil || canvas.Code != common.CodeSuccess || canvas.Data.ID == "" {
			t.Fatalf("audio canvas: %s", raw)
		}
		post := func(fields string) []byte {
			t.Helper()
			_, reply := request("POST", "/agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"query":"check","files":[],"inputs":{},"release":false,%s}`, canvas.Data.ID, fields))
			return reply
		}
		for _, bad := range []string{`null`, `""`, `"unknown"`, `false`, `42`, `{}`} {
			raw := post(`"stream":true,"audio_output":` + bad)
			var reply struct{ Code common.ErrorCode }
			if json.Unmarshal(raw, &reply) != nil || reply.Code != common.CodeArgumentError || probe.calls.Load() != 0 {
				t.Fatalf("invalid mode %s: %s", bad, raw)
			}
		}
		for _, test := range []struct {
			fields    string
			wantAudio bool
		}{
			{`"stream":true`, true},
			{`"stream":true,"audio_output":"none"`, false},
			{`"stream":true,"audio_output":"configured"`, true},
			{`"stream":false,"audio_output":"configured"`, false},
		} {
			before := probe.calls.Load()
			raw := post(test.fields)
			added := probe.calls.Load() - before
			expected := int32(0)
			if test.wantAudio {
				expected = 1
			}
			if added != expected || bytes.Contains(raw, []byte("audio/mpeg")) != test.wantAudio || !bytes.Contains(raw, []byte("Echo check")) {
				t.Fatalf("request %s calls=%d response=%s", test.fields, added, raw)
			}
		}
	})
	t.Run("OpenAI completion, native form and terminal state", func(t *testing.T) {
		body := func(payload map[string]any) (int, []byte) {
			t.Helper()
			payload["agent_id"] = id
			payload["openai-compatible"] = true
			raw, err := json.Marshal(payload)
			if err != nil {
				t.Fatal(err)
			}
			return request("POST", "/agents/chat/completions", string(raw))
		}
		var reply struct {
			ID      string
			Object  string
			Model   string
			Code    *int
			Choices []struct {
				Message struct{ Role, Content string }
				Finish  string `json:"finish_reason"`
			}
			Usage struct {
				Prompt     int `json:"prompt_tokens"`
				Completion int `json:"completion_tokens"`
				Total      int `json:"total_tokens"`
			}
		}
		status, raw := body(map[string]any{"model": "ignored-client-model", "messages": []any{
			map[string]any{"role": "user", "content": "old question"}, map[string]any{"role": "user", "content": []any{map[string]any{"type": "image_url", "image_url": "unused"}, map[string]any{"type": "text", "text": "fresh"}}}}})
		if status != 200 || json.Unmarshal(raw, &reply) != nil || reply.Code != nil || reply.Object != "chat.completion" || reply.Model != id || len(reply.ID) != 32 || len(reply.Choices) != 1 || reply.Choices[0].Message.Content != "Echo fresh" || reply.Choices[0].Finish != "stop" || reply.Usage.Prompt != tokenizer.NumTokensFromString("fresh") || reply.Usage.Total != reply.Usage.Prompt+reply.Usage.Completion {
			t.Fatalf("nonstream %d %s", status, raw)
		}
		status, raw = body(map[string]any{"session_id": "unknown", "query": "missing"})
		if status != 404 || !bytes.Contains(raw, []byte("not_found_error")) {
			t.Fatalf("unknown session %d %s", status, raw)
		}
		// A user-supplied session ID can only address that actor's SQL agent row.
		for _, tc := range []struct {
			user, source, history string
			status                int
		}{
			{"other", "agent", "[]", 404}, {owner, "chat", "[]", 404}, {owner, "agent", "{}", 500}, {owner, "agent", "[]", 200},
		} {
			sid := utility.GenerateUUID()
			j.Event("reserve-agent-session-boundary", map[string]any{"session_id": sid, "agent_id": id})
			if _, err := pool.ExecContext(t.Context(), `INSERT INTO t_ai_api4conversations(id,dialog_id,user_id,source,message,reference) VALUES ($1,$2,$3,$4,$5::jsonb,'[]')`, sid, id, tc.user, tc.source, tc.history); err != nil {
				t.Fatal(err)
			}
			status, raw := body(map[string]any{"session_id": sid, "query": "question"})
			if status != tc.status {
				t.Fatalf("SQL session status %d want %d: %s", status, tc.status, raw)
			}
			var history, refs string
			if err := read.QueryRowContext(t.Context(), `SELECT message::text,reference::text FROM t_ai_api4conversations WHERE id=$1`, sid).Scan(&history, &refs); err != nil {
				t.Fatal(err)
			}
			if tc.status == 200 {
				if !strings.Contains(history, "Echo question") || refs == "[]" {
					t.Fatal(history, refs)
				}
			} else if history != tc.history || refs != "[]" {
				t.Fatal("rejected turn changed SQL")
			}
		}
		const draft = `{"components":{"wait":{"obj":{"component_name":"UserFillUp","params":{"inputs":{"approval":{"type":"text"}},"tips":"Approve {{sys.query}}"}},"downstream":["done"],"upstream":[]},"done":{"obj":{"component_name":"Message","params":{"text":"Accepted {{wait@approval}}"}},"downstream":[],"upstream":["wait"]}}}`
		_, raw = request("PUT", "/agents/"+id, `{"dsl":`+draft+`}`)
		if !bytes.Contains(raw, []byte(`"code":0`)) {
			t.Fatal(string(raw))
		}

		_, waitBody := request("POST", "/agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"query":"native"}`, id))
		var native struct {
			Code int
			Data service.AgentRunEvent
		}
		if json.Unmarshal(waitBody, &native) != nil || native.Code != 0 || native.Data.Event != "user_inputs" || native.Data.Data["tips"] != "Approve native" || native.Data.Data["inputs"] == nil || native.Data.SessionID == "" {
			t.Fatalf("agent JSON form %s", waitBody)
		}
		assertSession := func(sid string, turns, messages, refs int) {
			t.Helper()
			var ok bool
			err := read.QueryRowContext(t.Context(), `SELECT jsonb_array_length(message)=$4 AND jsonb_array_length(reference)=$5
 AND jsonb_array_length(dsl->'history')=$4 AND jsonb_array_length(dsl#>'{globals,sys.history}')=$4
 AND dsl#>>'{history,0,0}'='user' AND dsl#>>'{history,0,1}'='native'
 AND (dsl#>>'{globals,sys.conversation_turns}')::int=$6 AND round=$6 AND dsl#>>'{globals,sys.user_id}'=$3
 AND ($5=0 OR dsl#>>'{history,2,1,content}'='Accepted approved')
 FROM t_ai_api4conversations WHERE id=$1 AND dialog_id=$2 AND user_id=$3 AND source='agent'`, sid, id, owner, messages, refs, turns).Scan(&ok)
			if err != nil || !ok {
				t.Fatalf("session readback after %d turns: %v", turns, err)
			}
		}
		sid := native.Data.SessionID
		assertSession(sid, 1, 1, 0)
		_, answerBody := request("POST", "/agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"session_id":%q,"inputs":{"approval":{"type":"object","value":"\"approved\""}}}`, id, native.Data.SessionID))
		if json.Unmarshal(answerBody, &native) != nil || native.Code != 0 || native.Data.Event != "message_end" || native.Data.Data["content"] != "Accepted approved" {
			t.Fatalf("agent JSON answer %s", answerBody)
		}
		if native.Data.SessionID != sid {
			t.Fatal("session changed on resume")
		}
		assertSession(sid, 2, 3, 1)
		status, raw = body(map[string]any{"stream": true, "question": "initial"})
		var session string
		for _, line := range strings.Split(string(raw), "\n") {
			frame, ok := strings.CutPrefix(line, "data: ")
			if !ok {
				continue
			}
			var ev struct {
				ID      string
				Choices []struct {
					Finish string `json:"finish_reason"`
					Delta  struct {
						Wait struct {
							Node   string `json:"cpn_id"`
							Tips   string
							Inputs map[string]any
						} `json:"waiting_for_user"`
					}
				}
			}
			if json.Unmarshal([]byte(frame), &ev) != nil || len(ev.Choices) != 1 {
				t.Fatal("invalid wait frame", line)
			}
			c := ev.Choices[0]
			if c.Finish == "waiting_for_user" && c.Delta.Wait.Node == "wait" && c.Delta.Wait.Tips == "Approve initial" && c.Delta.Wait.Inputs["approval"] != nil {
				session = ev.ID
			}
		}
		if session == "" || status != 200 || bytes.Contains(raw, []byte("[DONE]")) {
			t.Fatalf("waiting %d %s", status, raw)
		}
		scope, _ := json.Marshal([]string{owner, id, session})
		key := fmt.Sprintf("agent:chat:%x", sha256.Sum256(scope))
		rid, err := redisRead.Get(t.Context(), key).Result()
		if err != nil {
			t.Fatal(err)
		}
		if n, err := redisRead.Exists(t.Context(), "agent:cp:"+rid).Result(); err != nil || n != 1 {
			t.Fatal("waiting checkpoint")
		}
		status, raw = body(map[string]any{"session_id": session, "query": "yes", "stream": true})
		if status != 200 || !bytes.Contains(raw, []byte("Accepted yes")) || !bytes.Contains(raw, []byte(`"finish_reason":"stop"`)) || !bytes.HasSuffix(raw, []byte("data: [DONE]\n\n")) {
			t.Fatalf("resume %d %s", status, raw)
		}
		if n, err := redisRead.Exists(t.Context(), "agent:cp:"+rid, "agent:execution:"+rid+":lock").Result(); err != nil || n != 0 {
			t.Fatal("completed resource survived")
		}
		status, raw = body(map[string]any{"query": "again"})
		if status != 409 || !bytes.Contains(raw, []byte("Approve again")) {
			t.Fatalf("nonstream form %d %s", status, raw)
		}
		_, raw = request("PUT", "/agents/"+id, `{"dsl":`+dsl+`}`)
		if !bytes.Contains(raw, []byte(`"code":0`)) {
			t.Fatal(string(raw))
		}
		j.Event("agent-openai-real-workflow", map[string]any{"session": session, "run": rid, "completion": "Echo fresh", "resumed": "Accepted yes", "terminal": "stop", "checkpoint_absent": true})
	})

	// An editor-shaped Iteration with two independent forms exercises the actual
	// HTTP transport, persisted checkpoints, and one-at-a-time resumes.
	t.Run("loop messages and terminal output", func(t *testing.T) {
		const draft = `{"graph":{"nodes":[{"id":"tick","parentId":"loop"}]},"components":{
 "begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["loop"]},
 "loop":{"obj":{"component_name":"Loop","params":{"maximum_loop_count":3}},"upstream":["begin"],"downstream":["final"]},
 "tick":{"obj":{"component_name":"Message","params":{"text":"tick"}},"upstream":[],"downstream":[]},
 "final":{"obj":{"component_name":"Message","params":{"text":"done"}},"upstream":["loop"],"downstream":[]}}}`
		_, raw := request("PUT", "/agents/"+id, `{"dsl":`+draft+`}`)
		if !bytes.Contains(raw, []byte(`"code":0`)) {
			t.Fatal("loop draft update failed")
		}
		for _, stream := range []bool{false, true} {
			_, body := request("POST", "/agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"query":"check","stream":%t,"release":false}`, id, stream))
			var sid string
			if stream {
				var text string
				var ends, ticks int
				var loopFinished, final bool
				for _, line := range strings.Split(string(body), "\n") {
					payload, ok := strings.CutPrefix(line, "data: ")
					if !ok {
						continue
					}
					var ev service.AgentRunEvent
					if err := json.Unmarshal([]byte(payload), &ev); err != nil || ev.SessionID == "" {
						t.Fatal("invalid SSE", err)
					}
					if sid != "" && sid != ev.SessionID {
						t.Fatal("mixed session IDs")
					}
					sid = ev.SessionID
					switch ev.Event {
					case "message":
						text += service.AgentMessageText(ev.Data)
						if ev.Data["component_id"] == "tick" {
							if loopFinished {
								t.Fatal("iteration was buffered until macro completion")
							}
							ticks++
						}
					case "node_finished":
						if ev.Data["component_id"] == "loop" {
							loopFinished = true
						}
					case "workflow_finished":
						final = true
					case "message_end":
						ends++
					case "cancelled", "error":
						t.Fatal(ev.Event)
					}
				}
				if !final || !loopFinished || ticks != 3 || ends != 4 || text != "tickticktickdone" || !bytes.HasSuffix(body, []byte("data:[DONE]\n\n")) {
					t.Fatalf("unexpected loop: %s", body)
				}
				j.Event("go-loop-wire", map[string]any{"frames": string(body)})
			} else {
				var response struct {
					Code int
					Data service.AgentRunEvent
				}
				if json.Unmarshal(body, &response) != nil || response.Code != 0 || response.Data.Event != "message_end" || response.Data.Data["content"] != "tickticktickdone" {
					t.Fatalf("buffered loop: %s", body)
				}
				sid = response.Data.SessionID
			}
			var ok bool
			err := read.QueryRowContext(t.Context(), `SELECT jsonb_array_length(message)=2 AND message#>>'{1,content}'='tickticktickdone'
   AND jsonb_array_length(dsl->'history')=2 AND dsl#>>'{history,1,1,content}'='done'
   AND dsl#>>'{globals,sys.conversation_turns}'='1' FROM t_ai_api4conversations WHERE id=$1 AND dialog_id=$2 AND user_id=$3 AND source='agent'`, sid, id, owner).Scan(&ok)
			if err != nil || !ok {
				t.Fatal("unexpected loop history", err)
			}
		}
	})
	t.Run("answer before a form", func(t *testing.T) {
		const draft = `{"components":{"begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["before"]},"before":{"obj":{"component_name":"Message","params":{"text":"Before input"}},"upstream":["begin"],"downstream":["wait"]},"wait":{"obj":{"component_name":"UserFillUp","params":{"inputs":{"approval":{"type":"text"}},"tips":"Enter reply"}},"downstream":["done"],"upstream":["before"]},"done":{"obj":{"component_name":"Message","params":{"text":"Accepted {{wait@approval}}"}},"downstream":[],"upstream":["wait"]}}}`
		_, raw := request("PUT", "/agents/"+id, `{"dsl":`+draft+`}`)
		if !bytes.Contains(raw, []byte(`"code":0`)) {
			t.Fatal("draft update failed")
		}
		// The shared and authoring forms send an empty query with structured inputs.
		botPath := "/agentbots/" + id + "/completions"
		status, pause := request("POST", botPath, `{"stream":true,"audio_output":"none","query":"check","session_id":null,"files":[],"inputs":{},"release":false}`)
		if status != 200 || !bytes.Contains(pause, []byte(`"event":"user_inputs"`)) || !bytes.Contains(pause, []byte(`"event":"message_end"`)) || !bytes.Contains(pause, []byte("Before input")) || bytes.Contains(pause, []byte(`"input_spec"`)) {
			t.Fatalf("bot pause: %s", pause)
		}
		var bot service.AgentRunEvent
		first := strings.SplitN(string(pause), "\n", 2)[0]
		if err := json.Unmarshal([]byte(strings.TrimPrefix(first, "data: ")), &bot); err != nil || bot.SessionID == "" {
			t.Fatal("invalid bot response", err)
		}
		_, continued := request("POST", botPath, fmt.Sprintf(`{"stream":true,"audio_output":"none","query":"","session_id":%q,"files":[],"inputs":{"approval":{"type":"text","value":"approved","order":0}}}`, bot.SessionID))
		if !bytes.Contains(continued, []byte("Accepted approved")) || bytes.Contains(continued, []byte("Before input")) {
			t.Fatalf("bot resume: %s", continued)
		}
		j.Event("go-bot-early-wire", map[string]any{"turn": 1, "frames": string(pause)})
		j.Event("go-bot-early-wire", map[string]any{"turn": 2, "frames": string(continued)})
		var sqlOK bool
		if err := read.QueryRowContext(t.Context(), `SELECT round=2 AND jsonb_array_length(message)=4
 AND message#>>'{1,runtime_pause,tips}'='Enter reply' AND message#>>'{3,content}'='Accepted approved'
 AND message#>'{3,runtime_pause}' IS NULL
 FROM t_ai_api4conversations WHERE id=$1 AND dialog_id=$2 AND user_id=$3 AND source='agent'`, bot.SessionID, id, owner).Scan(&sqlOK); err != nil || !sqlOK {
			t.Fatal("agentbot round or session", err)
		}
		firstSession := bot.SessionID
		for _, stream := range []bool{false, true} {
			_, wait := request("POST", "/agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"stream":%t,"audio_output":"none","query":"check","session_id":null,"files":[],"inputs":{},"release":false}`, id, stream))
			var sid string
			if stream {
				decode := func(raw []byte) []service.AgentRunEvent {
					t.Helper()
					var events []service.AgentRunEvent
					if !bytes.HasSuffix(raw, []byte("data:[DONE]\n\n")) {
						t.Fatal("missing completion marker")
					}
					for _, line := range strings.Split(string(raw), "\n") {
						if payload, ok := strings.CutPrefix(line, "data: "); ok {
							var event service.AgentRunEvent
							if json.Unmarshal([]byte(payload), &event) != nil || event.SessionID == "" {
								t.Fatal("invalid frame")
							}
							if sid != "" && sid != event.SessionID {
								t.Fatal("unexpected session change")
							}
							sid = event.SessionID
							events = append(events, event)
						}
					}
					return events
				}
				events := decode(wait)
				if len(events) < 3 || events[len(events)-1].Event != "waiting_for_user" || events[len(events)-2].Event != "message_end" || bytes.Count(wait, []byte(`"event":"message"`)) != 1 {
					t.Fatalf("partial stream: %s", wait)
				}
				j.Event("go-early-answer-wire", map[string]any{"turn": 1, "frames": string(wait)})
				_, reply := request("POST", "/agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"stream":true,"audio_output":"none","query":"","session_id":%q,"files":[],"inputs":{"approval":{"type":"text","value":"approved","order":0}}}`, id, sid))
				events = decode(reply)
				if events[len(events)-1].Event != "workflow_finished" || bytes.Contains(reply, []byte("Before input")) || bytes.Count(reply, []byte(`"event":"message"`)) != 1 || !bytes.Contains(reply, []byte("Accepted approved")) {
					t.Fatalf("replayed answer: %s", reply)
				}
				j.Event("go-early-answer-wire", map[string]any{"turn": 2, "frames": string(reply)})
			} else {
				var response struct {
					Code int
					Data service.AgentRunEvent
				}
				if json.Unmarshal(wait, &response) != nil || response.Code != 0 || response.Data.Event != "user_inputs" || response.Data.Data["content"] != "Before input" || response.Data.Data["tips"] != "Enter reply" || response.Data.Data["inputs"] == nil {
					t.Fatalf("missing form: %s", wait)
				}
				sid = response.Data.SessionID
				_, reply := request("POST", "/agents/chat/completions", fmt.Sprintf(`{"agent_id":%q,"session_id":%q,"query":"approved","release":false}`, id, sid))
				if json.Unmarshal(reply, &response) != nil || response.Code != 0 || response.Data.Event != "message_end" || response.Data.Data["content"] != "Accepted approved" {
					t.Fatalf("resume: %s", reply)
				}
			}
			if sid == "" || sid == firstSession {
				t.Fatal("missing or reused session")
			}
			firstSession = sid
			var ok bool
			err := read.QueryRowContext(t.Context(), `SELECT jsonb_array_length(message)=4 AND message#>>'{1,content}'='Before input'
  AND message#>>'{1,runtime_pause,tips}'='Enter reply' AND message#>>'{1,runtime_pause,answer_completed}'='true'
  AND message#>>'{1,runtime_pause,inputs,approval,type}'='text' AND message#>>'{3,content}'='Accepted approved'
  AND message#>'{3,runtime_pause}' IS NULL AND dsl#>>'{globals,sys.conversation_turns}'='2' AND round=2
  FROM t_ai_api4conversations WHERE id=$1 AND dialog_id=$2 AND user_id=$3 AND source='agent'`, sid, id, owner).Scan(&ok)
			if err != nil || !ok {
				t.Fatal("incomplete session", stream, err)
			}
		}
		_, raw = request("PUT", "/agents/"+id, `{"dsl":`+dsl+`}`)
		if !bytes.Contains(raw, []byte(`"code":0`)) {
			t.Fatal("failed to restore draft")
		}
	})
	t.Run("parallel forms round trip", func(t *testing.T) {
		const draft = `{"globals":{"env.items":["first","second"]},"variables":{"items":{"value":["first","second"],"type":"array"}},"history":[{"role":"user","content":"old"}],"graph":{"nodes":[{"id":"wait","parentId":"p"}]},"components":{"p":{"obj":{"component_name":"Iteration","params":{"items_ref":"env.items","max_concurrency":2,"outputs":{"answers":{"ref":"wait@user_input"}}}},"upstream":[],"downstream":["done"]},"wait":{"obj":{"component_name":"UserFillUp","params":{}},"upstream":[],"downstream":[]},"done":{"obj":{"component_name":"Message","params":{"text":"{{p@answers.0}} and {{p@answers.1}}"}},"upstream":["p"],"downstream":[]}}}`
		path := "/agents/" + id
		expectOK := func(method, suffix, body string) json.RawMessage {
			t.Helper()
			_, raw := request(method, path+suffix, body)
			var result struct {
				Code int             `json:"code"`
				Data json.RawMessage `json:"data"`
			}
			if json.Unmarshal(raw, &result) != nil || result.Code != 0 {
				t.Fatalf("%s %s: %s", method, suffix, raw)
			}
			return result.Data
		}
		var draftID string
		for range 2 {
			expectOK("PUT", "", "{\"dsl\":"+draft+"}")
			var current string
			if err := read.QueryRow("SELECT id FROM t_ai_user_canvas_version WHERE user_canvas_id=$1 AND NOT release AND dsl#>>'{components,p,obj,component_name}'='Iteration' ORDER BY create_time DESC LIMIT 1", id).Scan(&current); err != nil || draftID != "" && draftID != current {
				t.Fatal("draft missing or duplicated", err)
			}
			draftID = current
		}
		expectOK("POST", "/publish", "")
		var promoted bool
		if err := read.QueryRow("SELECT release FROM t_ai_user_canvas_version WHERE id=$1", draftID).Scan(&promoted); err != nil || !promoted {
			t.Fatal("matching draft did not become the release", err)
		}
		reset := expectOK("POST", "/reset", "")
		var persisted string
		var versions int
		if err := read.QueryRow("SELECT dsl FROM t_ai_user_canvases WHERE id=$1", id).Scan(&persisted); err != nil {
			t.Fatal(err)
		}
		if err := read.QueryRow("SELECT count(*) FROM t_ai_user_canvas_version WHERE user_canvas_id=$1 AND release", id).Scan(&versions); err != nil || versions != 1 {
			t.Fatalf("versions=%d: %v", versions, err)
		}
		for _, raw := range []string{string(reset), persisted} {
			var d struct {
				History    []any
				Graph      struct{ Nodes []map[string]any }
				Components map[string]struct {
					Obj struct {
						Name string `json:"component_name"`
					}
				}
			}
			if json.Unmarshal([]byte(raw), &d) != nil || len(d.History) != 0 || d.Components["p"].Obj.Name != "Iteration" || len(d.Graph.Nodes) != 1 || d.Graph.Nodes[0]["parentId"] != "p" {
				t.Fatalf("reset draft did not round trip: %s", raw)
			}
		}
		run := func(body map[string]any) []service.AgentRunEvent {
			t.Helper()
			payload, err := json.Marshal(body)
			if err != nil {
				t.Fatal(err)
			}
			_, frames := request("POST", path+"/run", string(payload))
			var events []service.AgentRunEvent
			for _, line := range strings.Split(string(frames), "\n") {
				if v, ok := strings.CutPrefix(line, "data: "); ok {
					var ev service.AgentRunEvent
					if err := json.Unmarshal([]byte(v), &ev); err != nil {
						t.Fatal(err)
					}
					events = append(events, ev)
				}
			}
			if len(events) == 0 {
				t.Fatalf("no SSE frames: %s", frames)
			}
			return events
		}
		pause := func(events []service.AgentRunEvent) service.AgentRunEvent {
			t.Helper()
			ev := events[len(events)-1]
			if ev.Event != "waiting_for_user" {
				t.Fatalf("expected wait, got %v", events)
			}
			return ev
		}
		first := pause(run(map[string]any{}))
		specs, _ := first.Data["interrupts"].(map[string]any)
		if len(specs) != 2 {
			t.Fatalf("expected two interrupt targets: %v", first)
		}
		if size, err := redisRead.StrLen(t.Context(), "agent:cp:"+first.RunID).Result(); err != nil || size == 0 {
			t.Fatal("missing checkpoint", err)
		}
		resume := func(ev service.AgentRunEvent) []service.AgentRunEvent {
			t.Helper()
			spec := ev.Data["input_spec"].(map[string]any)
			return run(map[string]any{"run_id": ev.RunID, "interrupt_id": ev.Data["interrupt_id"], "resume": fmt.Sprintf("answer%.0f", spec["item_index"])})
		}
		second := pause(resume(first))
		if second.RunID != first.RunID || second.Data["interrupt_id"] == first.Data["interrupt_id"] {
			t.Fatal("stale interrupt or changed run")
		}
		events := resume(second)
		var answer string
		for _, ev := range events {
			if ev.Event == "message" {
				answer, _ = ev.Data["content"].(string)
			}
		}
		if answer != "answer0 and answer1" || events[len(events)-1].Event != "workflow_finished" {
			t.Fatalf("resume output: %v", events)
		}
		if n, err := redisRead.Exists(t.Context(), "agent:cp:"+first.RunID, "agent:execution:"+first.RunID+":lock").Result(); err != nil || n != 0 {
			t.Fatal("terminal resources", n, err)
		}
		stopped := pause(run(map[string]any{}))
		if stopped.SessionID == "" || stopped.TaskID != stopped.SessionID || stopped.TaskID == stopped.RunID {
			t.Fatal("invalid cancellation handle")
		}
		if status, _ := request("DELETE", "/agents/"+id+"/run", `{"run_id":"`+stopped.RunID+`"}`); status != 404 {
			t.Fatalf("retired route %d", status)
		}
		status, reply := request("POST", "/tasks/"+stopped.TaskID+"/cancel", "")
		if status != 200 || !bytes.Contains(reply, []byte(`"code":0`)) {
			t.Fatalf("cancel: %d %s", status, reply)
		}
		if size, err := redisRead.Exists(t.Context(), "agent:cp:"+stopped.RunID).Result(); err != nil || size != 0 {
			t.Fatal("stopped checkpoint", err)
		}
		// The completion endpoint resumes the outstanding form through the actor's
		// session pointer. Its message ID is stable within each SSE response.
		sessionID := strings.ReplaceAll(uuid.NewString(), "-", "")
		j.Event("reserve-agent-turn-before-insert", map[string]any{"session_id": sessionID, "agent_id": id})
		if _, err := pool.ExecContext(t.Context(), `INSERT INTO t_ai_api4conversations(id,dialog_id,user_id,source,message,reference) VALUES ($1,$2,$3,'agent','[{"role":"assistant","content":"hello"}]','[]')`, sessionID, id, owner); err != nil {
			t.Fatal(err)
		}
		scope, _ := json.Marshal([]string{owner, id, sessionID})
		sessionKey := fmt.Sprintf("agent:chat:%x", sha256.Sum256(scope))
		if n, err := redisRead.Exists(t.Context(), sessionKey).Result(); err != nil || n != 0 {
			t.Fatal("session key collision", err)
		}
		j.Event("reserve-public-agent-chat-session", map[string]any{"key": sessionKey})
		hook.mu.Lock()
		hook.keys[sessionKey] = true
		hook.mu.Unlock()
		chat := func(text string) []service.AgentRunEvent {
			t.Helper()
			data, _ := json.Marshal(map[string]any{"agent_id": id, "session_id": sessionID, "stream": true, "messages": []map[string]string{{"role": "user", "content": text}}})
			_, frames := request("POST", "/agents/chat/completions", string(data))
			if !strings.HasSuffix(string(frames), "data:[DONE]\n\n") || bytes.Count(frames, []byte("[DONE]")) != 1 {
				t.Fatalf("chat did not close SSE: %s", frames)
			}
			var events []service.AgentRunEvent
			for _, line := range strings.Split(string(frames), "\n") {
				payload, ok := strings.CutPrefix(line, "data: ")
				if !ok || payload == "[DONE]" {
					continue
				}
				var event service.AgentRunEvent
				if err := json.Unmarshal([]byte(payload), &event); err != nil {
					t.Fatal(err)
				}
				if event.SessionID != sessionID || event.TaskID != sessionID || event.TaskID == event.RunID || event.MessageID == "" || event.CreatedAt <= 0 || (len(events) > 0 && event.MessageID != events[0].MessageID) {
					t.Fatalf("chat frame identity: %+v", event)
				}
				events = append(events, event)
			}
			if len(events) == 0 {
				t.Fatal("no chat events")
			}
			return events
		}
		firstChat := pause(chat("start"))
		queryFor := func(ev service.AgentRunEvent) string {
			return fmt.Sprintf("form%.0f", ev.Data["input_spec"].(map[string]any)["item_index"])
		}
		secondChat := pause(chat(queryFor(firstChat)))
		result := chat(queryFor(secondChat))
		types := map[string]bool{}
		for _, ev := range result {
			if ev.RunID != firstChat.RunID || secondChat.RunID != firstChat.RunID {
				t.Fatal("chat session changed run")
			}
			types[ev.Event] = true
			if ev.Event == "message" && ev.Data["content"] != "form0 and form1" {
				t.Fatalf("chat answer: %v", ev)
			}
		}
		for _, kind := range []string{"node_started", "node_finished", "message", "message_end", "workflow_finished"} {
			if !types[kind] {
				t.Fatalf("missing %s: %v", kind, result)
			}
		}
		var messages, refs int
		var initialText, firstText, userText, storedAnswer, messageID string
		if err := read.QueryRowContext(t.Context(), `SELECT jsonb_array_length(message),jsonb_array_length(reference),message->1->>'content',message->2->>'content',message->3->>'content',message->4->>'content',message->4->>'id' FROM t_ai_api4conversations WHERE id=$1 AND message->0->>'content'='hello'`, sessionID).Scan(&messages, &refs, &initialText, &firstText, &userText, &storedAnswer, &messageID); err != nil || messages != 5 || refs != 1 || initialText != "start" || firstText != queryFor(firstChat) || userText != queryFor(secondChat) || storedAnswer != "form0 and form1" || messageID != result[0].MessageID {
			t.Fatalf("committed turn mismatch %d %d %q %q %q %v", messages, refs, userText, storedAnswer, messageID, err)
		}
		j.Event("agent-session-readback", map[string]any{"messages": messages, "references": refs, "session_id": sessionID})
		if got, err := redisRead.Get(t.Context(), sessionKey).Result(); err != nil || got != firstChat.RunID {
			t.Fatal("independent session mapping", err)
		}
		j.Event("parallel-sse-two-resumes-and-stop", map[string]any{"run_id": first.RunID, "stopped_run": stopped.RunID, "ordered_answer": answer, "published_versions": versions})
	})

}

// go-redis encodes a nonzero-TTL SetNX as SET key value [PX|EX ttl] NX.
// Look only at command options; a value or expiry argument spelled NX does
// not make an ordinary SET into a lock claim.
func agentWireLockClaim(cmd redis.Cmder) (string, bool) {
	args := cmd.Args()
	if len(args) < 3 {
		return "", false
	}
	key, ok := args[1].(string)
	if !ok {
		return "", false
	}
	switch strings.ToLower(cmd.Name()) {
	case "setnx":
		return key, len(args) == 3
	case "set":
		nx := false
		for i := 3; i < len(args); i++ {
			var option string
			switch value := args[i].(type) {
			case string:
				option = value
			case []byte:
				option = string(value)
			default:
				return "", false
			}
			switch strings.ToUpper(option) {
			case "NX":
				if nx {
					return "", false
				}
				nx = true
			case "EX", "PX", "EXAT", "PXAT":
				if i+1 >= len(args) {
					return "", false
				}
				i++
			case "KEEPTTL", "GET":
			default:
				return "", false
			}
		}
		return key, nx
	default:
		return "", false
	}
}

func agentWireRunKeys(runID string) []string {
	return []string{"agent:execution:" + runID, "agent:execution:" + runID + ":cancel", "agent:execution:" + runID + ":lock", "agent:cp:" + runID}
}

func (h *agentWireRedisJournal) registeredRunKeys(runID string) ([]string, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	expected := agentWireRunKeys(runID)
	for _, key := range expected {
		if !h.keys[key] {
			return nil, fmt.Errorf("public run %s has an unregistered key %s", runID, key)
		}
	}
	if len(h.keys) < 4 {
		return nil, fmt.Errorf("no complete public run key reservation")
	}
	return expected, nil
}

type agentWireFakeJournal struct{ events []map[string]any }

func (j *agentWireFakeJournal) Event(event string, fields map[string]any) {
	value := map[string]any{"event": event}
	for key, item := range fields {
		value[key] = item
	}
	j.events = append(j.events, value)
}

type agentWireFakeRedisReader struct {
	calls int
	keys  []string
	count int64
	err   error
}

func (r *agentWireFakeRedisReader) Exists(ctx context.Context, keys ...string) *redis.IntCmd {
	r.calls++
	r.keys = append([]string(nil), keys...)
	result := redis.NewIntCmd(ctx, "exists")
	result.SetVal(r.count)
	result.SetErr(r.err)
	return result
}

func TestAgentWireRedisJournalReservesActualSetNXBeforeNext(t *testing.T) {
	const runID = "0123456789abcdef0123456789abcdef"
	key := "agent:execution:" + runID + ":lock"
	cases := []struct {
		name    string
		args    []any
		reserve bool
	}{
		{"actual SET PX NX", []any{"set", key, "token", "px", int64((6 * time.Minute).Milliseconds()), "nx"}, true},
		{"actual SET EX NX", []any{"SET", key, "token", "EX", int64(360), "NX"}, true},
		{"SET NX before expiry", []any{"set", key, "token", "NX", "PX", int64(1000)}, true},
		{"legacy SETNX", []any{"setnx", key, "token"}, true},
		{"ordinary SET", []any{"set", key, "token", "PX", int64(1000)}, false},
		{"NX value is not option", []any{"set", key, "NX"}, false},
		{"NX expiry argument is not option", []any{"set", key, "token", "PX", "NX"}, false},
		{"ordinary SET GET", []any{"set", key, "token", "GET"}, false},
		{"XX is not NX", []any{"set", key, "token", "EX", int64(60), "XX"}, false},
		{"unrelated namespace", []any{"set", "other:lock", "token", "NX"}, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			journal := &agentWireFakeJournal{}
			read := &agentWireFakeRedisReader{}
			hook := &agentWireRedisJournal{j: journal, read: read, keys: map[string]bool{}}
			nextCalled := false
			sentinel := errors.New("next sentinel")
			next := func(_ context.Context, actual redis.Cmder) error {
				nextCalled = true
				if actual.Args()[1] != tc.args[1] {
					t.Fatal("hook changed business command")
				}
				if tc.reserve {
					if read.calls != 1 || len(journal.events) != 1 {
						t.Fatalf("next reached before reservation/probe: %d %+v", read.calls, journal.events)
					}
					if journal.events[0]["event"] != "reserve-public-agent-run-before-redis-write" || journal.events[0]["run_id"] != runID {
						t.Fatal("wrong reservation event")
					}
					if _, err := hook.registeredRunKeys(runID); err != nil {
						t.Fatal(err)
					}
					expectedKeys := []string{"agent:execution:" + runID, "agent:execution:" + runID + ":cancel", "agent:execution:" + runID + ":lock", "agent:cp:" + runID}
					registered, ok := journal.events[0]["keys"].([]string)
					if !ok || strings.Join(registered, "|") != strings.Join(expectedKeys, "|") || strings.Join(read.keys, "|") != strings.Join(expectedKeys, "|") {
						t.Fatalf("wrong four-key reservation/probe before next: registered=%v probed=%v", registered, read.keys)
					}
				} else if read.calls != 0 || len(journal.events) != 0 || len(hook.keys) != 0 {
					t.Fatal("ordinary SET was incorrectly treated as run allocation")
				}
				return sentinel
			}
			err := hook.ProcessHook(next)(context.Background(), redis.NewStatusCmd(context.Background(), tc.args...))
			if !nextCalled || !errors.Is(err, sentinel) {
				t.Fatalf("next result not preserved: %v", err)
			}
		})
	}
}

func TestAgentWireRedisJournalRefusesOccupiedRunBeforeNext(t *testing.T) {
	const runID = "0123456789abcdef0123456789abcdef"
	for _, read := range []*agentWireFakeRedisReader{{count: 1}, {err: errors.New("probe unavailable")}} {
		hook := &agentWireRedisJournal{j: &agentWireFakeJournal{}, read: read, keys: map[string]bool{}}
		nextCalled := false
		err := hook.ProcessHook(func(context.Context, redis.Cmder) error { nextCalled = true; return nil })(context.Background(), redis.NewStatusCmd(context.Background(), "set", "agent:execution:"+runID+":lock", "token", "PX", int64(360000), "NX"))
		if err == nil || nextCalled || len(hook.keys) != 0 {
			t.Fatalf("failed reservation reached write: %v next=%v", err, nextCalled)
		}
	}
}
