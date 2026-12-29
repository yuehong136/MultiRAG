package handler_test

import (
	"bufio"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/handler"
	"multirag/internal/router"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/tokenizer"
)

func TestOpenAIChatRealRoute(t *testing.T) {
	path := os.Getenv("MULTIRAG_H_CHAT_DSN_FILE")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned H chat database required")
		}
		t.Skip("requires an owned H chat PostgreSQL database")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal("read scratch input")
	}
	endpoint, err := url.Parse(strings.TrimSpace(string(raw)))
	if err != nil || endpoint.Hostname() != "127.0.0.1" || endpoint.Path != "/multirag_h_chat" {
		t.Fatal("invalid scratch database")
	}
	db, err := gorm.Open(postgres.Open(endpoint.String()), &gorm.Config{})
	if err != nil {
		t.Fatal("could not open scratch database")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	// Per-run schema keeps records and indexes isolated across concurrent runs.
	schema := "h_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	if err := db.Exec("CREATE SCHEMA " + schema).Error; err != nil {
		t.Fatal(err)
	}
	defer db.Exec("DROP SCHEMA " + schema + " CASCADE")
	opts := endpoint.Query()
	opts.Set("search_path", schema)
	endpoint.RawQuery = opts.Encode()
	sqlDB, err := sql.Open("pgx", endpoint.String())
	if err != nil {
		t.Fatal(err)
	}
	defer sqlDB.Close()
	scoped, err := gorm.Open(postgres.New(postgres.Config{Conn: sqlDB}), &gorm.Config{})
	if err != nil {
		t.Fatal(err)
	}
	old := dao.DB
	dao.DB = scoped
	defer func() { dao.DB = old }()
	if err := scoped.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.APIToken{}, &entity.Chat{}, &entity.ChatSession{}, &entity.TenantLLM{}, &entity.TenantLangfuse{}, &entity.Knowledgebase{}, &entity.TenantModel{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}); err != nil {
		t.Fatal(err)
	}
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 1, DictPath: os.Getenv("RAG_DICT_PATH")}); err != nil {
		t.Fatal(err)
	}
	defer tokenizer.Close()
	previous := local.GetAdminStatus()
	local.SetAdminStatus(0, "test")
	defer local.SetAdminStatus(previous.Status, previous.Reason)
	create := func(v any) {
		t.Helper()
		if err := scoped.Create(v).Error; err != nil {
			t.Fatal(err)
		}
	}
	active := "1"
	owner := "h-owner"
	token := "h-test-bearer"
	key := "h-test-provider-key"
	name := "chat-from-numeric-binding"
	kind := "chat"
	create(&entity.User{ID: owner, Email: "h@example.invalid", Nickname: "h", AccessToken: &token, Status: &active, IsActive: true, IsAuthenticated: true})
	create(&entity.Tenant{ID: owner, Status: &active})
	create(&entity.UserTenant{ID: "membership", UserID: owner, TenantID: owner, Role: "owner", Status: &active})
	create(&entity.APIToken{TenantID: owner, Token: token})
	cancelled := make(chan struct{}, 1)
	var calls atomic.Int32
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var req struct {
			Model    string
			Stream   bool
			Messages []models.Message
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Error(err)
			return
		}
		if req.Model != name || r.Header.Get("Authorization") != "Bearer "+key {
			t.Errorf("wrong numeric binding for %q", req.Model)
		}
		if len(req.Messages) < 2 {
			t.Error("missing history")
			return
		}
		expectedPrompt := "Use supplied"
		if req.Messages[len(req.Messages)-1].Content == "cli" {
			expectedPrompt = "Use "
		}
		if req.Messages[0].Content != expectedPrompt {
			t.Errorf("system prompt %q", req.Messages[0].Content)
		}
		if !req.Stream {
			fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}]}`)
			return
		}
		fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"first\"}}]}\n\n")
		w.(http.Flusher).Flush()
		if req.Messages[len(req.Messages)-1].Content == "cancel" {
			select {
			case <-r.Context().Done():
				cancelled <- struct{}{}
			case <-time.After(5 * time.Second):
				t.Error("provider context was not canceled")
			}
			return
		}
		fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\" second\"}}]}\n\ndata: [DONE]\n\n")
	}))
	defer provider.Close()
	base := provider.URL
	binding := &entity.TenantLLM{TenantID: owner, LLMFactory: "OpenAI", LLMName: &name, ModelType: &kind, APIKey: &key, APIBase: &base, Status: active}
	create(binding)
	create(&entity.Chat{ID: "h-chat", TenantID: owner, LLMID: "inactive-name", TenantLLMID: new(fmt.Sprint(binding.ID)), LLMSetting: entity.JSONMap{}, PromptConfig: entity.JSONMap{"system": "Use {knowledge}"}, KBIDs: entity.JSONSlice{}, Status: &active})
	catalog, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	mp := service.NewModelProviderServiceWithCatalog(catalog, nil)
	sess := service.NewChatSessionServiceWithModels(mp, service.NewChunkServiceWithModels(mp))
	h := handler.NewOpenAIChatHandler(service.NewOpenAIChatService(&sess.ChatPipelineService))
	route := router.NewRouter(handler.NewAuthHandler(), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, handler.NewChatSessionHandler(sess, nil), nil, nil, nil, nil, nil, nil, h, nil, nil)
	app := gin.New()
	route.Setup(app)
	api := httptest.NewServer(app)
	defer api.Close()
	send := func(ctx context.Context, auth, model, question string, stream bool) *http.Response {
		t.Helper()
		body, _ := json.Marshal(map[string]any{"model": model, "messages": []map[string]string{{"role": "user", "content": question}}, "stream": stream, "extra_body": map[string]any{"knowledge": "supplied", "reference": true}})
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, api.URL+"/api/v1/openai/h-chat/chat/completions", strings.NewReader(string(body)))
		if err != nil {
			t.Fatal(err)
		}
		if auth != "" {
			req.Header.Set("Authorization", "Bearer "+auth)
		}
		req.Header.Set("Content-Type", "application/json")
		res, err := api.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		return res
	}
	for _, auth := range []string{"", "wrong"} {
		r := send(t.Context(), auth, "model", "q", false)
		r.Body.Close()
		if r.StatusCode != 401 || calls.Load() != 0 {
			t.Fatal("unauthorized request reached provider", r.StatusCode)
		}
	}
	for _, selector := range []string{"model", strconv.FormatInt(binding.ID, 10)} {
		r := send(t.Context(), token, selector, "q", false)
		raw, err := io.ReadAll(r.Body)
		r.Body.Close()
		if err != nil || !strings.Contains(string(raw), `"content":"answer"`) || !strings.Contains(string(raw), `"reference":[]`) {
			t.Fatalf("non-stream response: %s %v", raw, err)
		}
	}
	r := send(t.Context(), token, "model", "q", true)
	raw, err = io.ReadAll(r.Body)
	r.Body.Close()
	if err != nil || !strings.Contains(string(raw), `"content":"first"`) || !strings.Contains(string(raw), `"content":" second"`) || !strings.Contains(string(raw), "\"reference\":[]") || !strings.HasSuffix(string(raw), "data: [DONE]\n\n") {
		t.Fatalf("stream response: %s", raw)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	r = send(ctx, token, "model", "cancel", true)
	line, err := bufio.NewReader(r.Body).ReadString('\n')
	if err != nil || !strings.Contains(line, `"content":"first"`) {
		t.Fatalf("first frame: %s %v", line, err)
	}
	cancel()
	r.Body.Close()
	select {
	case <-cancelled:
	case <-time.After(5 * time.Second):
		t.Fatal("provider did not observe disconnect")
	}
	if binary := os.Getenv("MULTIRAG_H_CHAT_CLI"); binary != "" {
		for _, stream := range []bool{false, true} {
			cmd := exec.CommandContext(t.Context(), binary, "-h", strings.TrimPrefix(api.URL, "http://"), "-t", token, fmt.Sprintf(`OPENAI_CHAT 'h-chat' 'cli' stream %t extra_body '{"reference":true}';`, stream))
			cmd.Env = append(os.Environ(), "HOME="+t.TempDir())
			raw, err := cmd.CombinedOutput()
			expected := "answer"
			if stream {
				expected = "first"
			}
			if err != nil || !strings.Contains(string(raw), expected) {
				t.Fatalf("compiled CLI stream=%t: %v %s", stream, err, raw)
			}
			t.Logf("compiled CLI stream=%t received %q", stream, expected)
		}
	}
	var count int
	if err := sqlDB.QueryRowContext(t.Context(), "SELECT count(*) FROM t_ai_conversations").Scan(&count); err != nil || count != 0 {
		t.Fatal("stateless OpenAI request wrote a session", count, err)
	}
	t.Logf("authenticated calls=%d; denied=2; numeric=%d; stream + cancellation observed; conversation rows=%d", calls.Load(), binding.ID, count)
}
