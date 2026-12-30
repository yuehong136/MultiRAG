package router

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/server/local"
	"multirag/internal/service"
)

type updateMemoryIndex struct {
	engine.DocEngine
	types.MemoryMessageStore
	calls   int
	failure bool
}

func (m *updateMemoryIndex) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	m.calls++
	id, err := req.MemoryScope()
	if err != nil || req.IndexNames[0] != "memory_memory-owner" || len(req.Filter) != 1 || req.Limit != 1 {
		return nil, errors.New("invalid scope")
	}
	if m.failure {
		return nil, errors.New("index unavailable")
	}
	if id == "filled" {
		return &types.SearchResult{Total: 1}, nil
	}
	return &types.SearchResult{}, nil
}
func TestMemoryUpdateHTTPAndSQL(t *testing.T) {
	dsn := os.Getenv("MULTIRAG_AFTER9D_B_MEMORY_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned memory scratch database required")
		}
		t.Skip("requires owned memory scratch database")
	}
	address, err := url.Parse(dsn)
	if err != nil || !strings.HasPrefix(strings.TrimPrefix(address.Path, "/"), "multirag_after9d_b_memory_") {
		t.Fatal("unowned database")
	}
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	pool, _ := db.DB()
	t.Cleanup(func() { pool.Close() })
	readback, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { readback.Close() })
	prev := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = prev })
	previousAdmin := local.GetAdminStatus()
	local.SetAdminStatus(0, "owned memory test")
	t.Cleanup(func() { local.SetAdminStatus(previousAdmin.Status, previousAdmin.Reason) })
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.User{}, &entity.UserTenant{}, &entity.APIToken{}, &entity.Memory{}, &entity.TenantLLM{}, &entity.TenantModel{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}); err != nil {
		t.Fatal(err)
	}
	active, access := "1", "active-memory-session"
	for _, id := range []string{"memory-owner", "memory-foreign"} {
		if err := db.Create(&entity.User{ID: id, Email: id + "@example.invalid", Nickname: id, AccessToken: &access, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := db.Create(&entity.Tenant{ID: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := db.Create(&entity.APIToken{TenantID: id, Token: "memory-token-" + id}).Error; err != nil {
			t.Fatal(err)
		}
	}
	zero, embd := "0", "20"
	description := "before"
	prompt := service.PromptAssembler{}.AssembleSystemPrompt([]string{"raw"})
	for _, m := range []*entity.Memory{{ID: "filled", Name: "memory", TenantID: "memory-owner", MemoryType: dao.CalculateMemoryType([]string{"raw", "semantic"}), MemorySize: 100, EmbdID: "embd", LLMID: "llm", TenantEmbdID: &embd, TenantLLMID: &zero, Permissions: "me", ForgettingPolicy: "FIFO", Temperature: 0.5, Description: &description, SystemPrompt: &prompt}, {ID: "empty", Name: "empty", TenantID: "memory-owner", MemorySize: 1, MemoryType: dao.CalculateMemoryType([]string{"raw"}), EmbdID: "embd", LLMID: "llm", Permissions: "me", ForgettingPolicy: "FIFO", SystemPrompt: &prompt}} {
		if err := db.Create(m).Error; err != nil {
			t.Fatal(err)
		}
	}
	gin.SetMode(gin.ReleaseMode)
	app := gin.New()
	index := &updateMemoryIndex{}
	(&Router{authHandler: handler.NewAuthHandler(), memoryHandler: handler.NewMemoryHandler(service.NewMemoryService(index))}).Setup(app)
	request := func(id, body, actor string) map[string]any {
		t.Helper()
		w := httptest.NewRecorder()
		method, path := "PUT", "/api/v1/memories/"+id
		if id == "" {
			method, path = "POST", "/api/v1/memories"
		}
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		if actor != "" {
			req.Header.Set("Authorization", "Bearer memory-token-"+actor)
		}
		app.ServeHTTP(w, req)
		var result map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil {
			t.Fatal(err)
		}
		return result
	}
	snapshot := func() string {
		t.Helper()
		var raw string
		if err := readback.QueryRow(`SELECT jsonb_agg(to_jsonb(x) ORDER BY id)::text FROM t_ai_memories x`).Scan(&raw); err != nil {
			t.Fatal(err)
		}
		return raw
	}
	maximum := strings.Repeat("x", service.MemoryNameLimit)
	if err := db.Create(&entity.Memory{ID: "max", Name: maximum, TenantID: "memory-owner", MemoryType: dao.CalculateMemoryType([]string{"raw"}), EmbdID: "embd", LLMID: "llm", Permissions: "me", ForgettingPolicy: "FIFO", SystemPrompt: &prompt}).Error; err != nil {
		t.Fatal(err)
	}
	before := snapshot()
	for _, id := range []string{"", "filled"} {
		for _, tc := range []struct{ name, message string }{
			{" \t　", "cannot be empty"},
			{strings.Repeat("界", common.AppNameLimit/3+1), "name length is"},
			{strings.Repeat("a", service.MemoryNameLimit+1), "memory name exceeds limit"},
			{maximum, "memory name exceeds limit"}, // automatic suffix would overflow the column
		} {
			body, err := json.Marshal(map[string]any{"name": tc.name, "llm_id": "llm", "embd_id": "embd", "memory_type": []string{"raw"}})
			if err != nil {
				t.Fatal(err)
			}
			result := request(id, string(body), "memory-owner")
			message, _ := result["message"].(string)
			if result["code"] != float64(common.CodeArgumentError) || !strings.Contains(message, tc.message) {
				t.Errorf("invalid memory name for id %q: expected argument error containing %q, got %v", id, tc.message, result)
			}
			if snapshot() != before {
				t.Fatal("invalid name changed memory rows")
			}
		}
	}
	for _, body := range []string{`{}`, `{"name":"memory"}`, `{"name":" memory ","permissions":" ME ","forgetting_policy":" fifo ","llm_id":"llm","embd_id":"embd","tenant_llm_id":"0","tenant_embd_id":"20","memory_type":["semantic","RAW","semantic"],"temperature":0.5,"memory_size":100,"description":"before"}`} {
		out := request("filled", body, "memory-owner")
		if out["code"] != float64(0) {
			t.Fatal("same config failed", out)
		}
		if snapshot() != before {
			t.Fatal("same config changed SQL/timestamps or prompts", body)
		}
	}
	if err := db.Model(&entity.Memory{}).Where("id = ?", "filled").Update("memory_size", 0).Error; err != nil {
		t.Fatal(err)
	}
	before = snapshot()
	if index.calls != 0 {
		t.Fatal("identical update queried the index")
	}
	for _, body := range []string{`{"memory_type":["episodic"]}`, `{"embd_id":"different"}`, `{"tenant_embd_id":"21"}`, `{"forgetting_policy":"invalid"}`, `{"tenant_llm_id":"invalid"}`, `{"memory_type":[]}`} {
		out := request("filled", body, "memory-owner")
		if out["code"] == float64(0) {
			t.Fatal("invalid or protected update accepted", body)
		}
		if snapshot() != before {
			t.Fatal("rejected update changed memory")
		}
	}
	for _, actor := range []string{"", "memory-foreign"} {
		out := request("filled", `{"description":"forbidden"}`, actor)
		if out["code"] == float64(0) {
			t.Fatal("foreign update accepted")
		}
		if snapshot() != before {
			t.Fatal("foreign request changed memory")
		}
	}
	out := request("filled", `{"name":" memory ","temperature":0,"description":"","avatar":"","permissions":"team"}`, "memory-owner")
	if out["code"] != float64(0) {
		t.Fatal(out)
	}
	var temp float64
	var desc, avatar, permissions, name string
	if err := readback.QueryRow(`SELECT temperature,description,avatar,permissions,name FROM t_ai_memories WHERE id='filled'`).Scan(&temp, &desc, &avatar, &permissions, &name); err != nil || name != "memory" || temp != 0 || desc != "" || avatar != "" || permissions != "team" {
		t.Fatal("explicit zero/empty/permission update missing", err)
	}
	before = snapshot()
	out = request("filled", `{"name":" memory ","temperature":0,"description":"","avatar":"","permissions":"team"}`, "memory-owner")
	if out["code"] != float64(0) || snapshot() != before {
		t.Fatal("second identical update was not a no-op")
	}
	if index.calls != 3 {
		t.Fatalf("protected update probes = %d", index.calls)
	}
	index.failure = true
	out = request("empty", `{"memory_type":["semantic"]}`, "memory-owner")
	if out["code"] == float64(0) || snapshot() != before {
		t.Fatal("index failure allowed update", out)
	}
	index.failure = false
	out = request("empty", `{"memory_type":["semantic","semantic"],"tenant_embd_id":"0"}`, "memory-owner")
	if out["code"] != float64(0) {
		t.Fatal("empty memory configuration update failed", out)
	}
	var kind, tenantEmbd int64
	var updatedPrompt string
	if err := readback.QueryRow(`SELECT memory_type,tenant_embd_id,system_prompt FROM t_ai_memories WHERE id='empty'`).Scan(&kind, &tenantEmbd, &updatedPrompt); err != nil || kind != dao.CalculateMemoryType([]string{"semantic"}) || tenantEmbd != 0 || updatedPrompt != (service.PromptAssembler{}).AssembleSystemPrompt([]string{"semantic"}) {
		t.Fatal("type/prompt/explicit zero mismatch", err)
	}
	before = snapshot()
	out = request("empty", `{"memory_type":["semantic"],"tenant_embd_id":"0"}`, "memory-owner")
	if out["code"] != float64(0) || snapshot() != before {
		t.Fatal("same empty-memory config was not a no-op")
	}

	t.Run("model instance and shared defaults", func(t *testing.T) {
		const owner = "memory-owner"
		chat, embedding := strings.Repeat("a", 32), strings.Repeat("b", 32)
		for _, row := range []any{
			&entity.TenantModelProvider{ID: "models", TenantID: owner, ProviderName: "Controlled"},
			&entity.TenantModelInstance{ID: "instance", ProviderID: "models", InstanceName: "Local"},
			&entity.TenantModel{ID: chat, ProviderID: "models", InstanceID: "instance", ModelName: "chat", ModelType: int(entity.ModelTypeChat)},
			&entity.TenantModel{ID: embedding, ProviderID: "models", InstanceID: "instance", ModelName: "vector", ModelType: int(entity.ModelTypeEmbedding)},
		} {
			if err := db.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
		create := request("", `{"name":"bindings","memory_type":["raw"],"llm_id":"chat@Local@Controlled","embd_id":"vector@Local@Controlled"}`, owner)
		if create["code"] != float64(0) {
			t.Fatal(create)
		}
		check := func(name, selector string, want *string) {
			t.Helper()
			var chatID, ref string
			var bound *string
			if err := readback.QueryRow("SELECT tenant_llm_id,embd_id,tenant_embd_id FROM t_ai_memories WHERE name=$1 AND tenant_id=$2", name, owner).Scan(&chatID, &ref, &bound); err != nil || chatID != chat || ref != selector || (want == nil) != (bound == nil) || want != nil && *bound != *want {
				t.Fatalf("incorrect binding for %s: %v, %q, %q, %v", name, err, chatID, ref, bound)
			}
		}
		check("bindings", "vector@Local@Controlled", &embedding)
		const shared = "shared-vector@Builtin"
		t.Setenv("TEI_MODEL", "shared-vector")
		t.Setenv("COMPOSE_PROFILES", "postgres,tei-cpu")
		t.Setenv("TEI_BASE_URL", "http://127.0.0.1:9999")
		sharedBody := `{"name":"shared","memory_type":["raw"],"llm_id":"chat@Local@Controlled","embd_id":"shared-vector@Builtin"}`
		before := snapshot()
		if got := request("", sharedBody, owner); got["code"] == float64(0) || snapshot() != before {
			t.Fatal("unassigned shared model accepted", got)
		}
		if err := db.Model(&entity.Tenant{}).Where("id = ?", owner).Update("embd_id", shared).Error; err != nil {
			t.Fatal(err)
		}
		if got := request("", sharedBody, owner); got["code"] != float64(0) {
			t.Fatal("owner's configured shared model unavailable", got)
		}
		check("shared", shared, nil)
		var id string
		if err := readback.QueryRow("SELECT id FROM t_ai_memories WHERE name='bindings'").Scan(&id); err != nil {
			t.Fatal(err)
		}
		if got := request(id, `{"embd_id":"shared-vector@Builtin"}`, owner); got["code"] != float64(0) {
			t.Fatal(got)
		}
		check("bindings", shared, nil)
		if got := request(id, `{"embd_id":"vector@Local@Controlled"}`, owner); got["code"] != float64(0) {
			t.Fatal(got)
		}
		check("bindings", "vector@Local@Controlled", &embedding)
		kind, name := "embedding", "shared-vector"
		if err := db.Create(&entity.TenantLLM{TenantID: owner, LLMFactory: "Builtin", LLMName: &name, ModelType: &kind, Status: "0"}).Error; err != nil {
			t.Fatal(err)
		}
		before = snapshot()
		if got := request(id, `{"embd_id":"shared-vector@Builtin"}`, owner); got["code"] == float64(0) || snapshot() != before {
			t.Fatal("disabled shared model accepted", got)
		}
	})
}
