package handler

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
)

type fakeChatChannelService struct {
	statusFn func(ctx context.Context, actor, id string, generation int) (map[string]any, common.ErrorCode, error)
	createFn func(tenantID, name, channelType string, config entity.JSONMap, chatID *string) (*entity.ChatChannel, error)
	listFn   func(ctx context.Context, tenantID string) ([]*entity.ChatChannelListResponse, error)
	getFn    func(userID, channelID string) (*entity.ChatChannel, common.ErrorCode, error)
	updateFn func(userID, channelID string, req map[string]interface{}) (*entity.ChatChannel, common.ErrorCode, error)
	deleteFn func(userID, channelID string) (bool, common.ErrorCode, error)
}

func (f fakeChatChannelService) CreateChatChannel(ctx context.Context, tenantID, name, channelType string, config entity.JSONMap, chatID *string) (*entity.ChatChannel, error) {
	if f.createFn == nil {
		return nil, errors.New("unexpected CreateChatChannel call")
	}
	return f.createFn(tenantID, name, channelType, config, chatID)
}

func (f fakeChatChannelService) List(ctx context.Context, tenantID string) ([]*entity.ChatChannelListResponse, error) {
	if f.listFn == nil {
		return nil, errors.New("unexpected List call")
	}
	return f.listFn(ctx, tenantID)
}

func (f fakeChatChannelService) GetChatChannel(ctx context.Context, userID, channelID string) (*entity.ChatChannel, common.ErrorCode, error) {
	if f.getFn == nil {
		return nil, common.CodeServerError, errors.New("unexpected GetChatChannel call")
	}
	return f.getFn(userID, channelID)
}

func (f fakeChatChannelService) UpdateChatChannel(ctx context.Context, userID, channelID string, req map[string]interface{}) (*entity.ChatChannel, common.ErrorCode, error) {
	if f.updateFn == nil {
		return nil, common.CodeServerError, errors.New("unexpected UpdateChatChannel call")
	}
	return f.updateFn(userID, channelID, req)
}

func (f fakeChatChannelService) DeleteChatChannel(ctx context.Context, userID, channelID string) (bool, common.ErrorCode, error) {
	if f.deleteFn == nil {
		return false, common.CodeServerError, errors.New("unexpected DeleteChatChannel call")
	}
	return f.deleteFn(userID, channelID)
}

func TestChatChannelHandlerCreateSuccess(t *testing.T) {
	gin.SetMode(gin.TestMode)

	var gotTenantID, gotName, gotChannel string
	var gotConfig entity.JSONMap
	var gotChatID *string

	h := &ChatChannelHandler{
		chatChannelService: fakeChatChannelService{
			createFn: func(tenantID, name, channelType string, config entity.JSONMap, chatID *string) (*entity.ChatChannel, error) {
				gotTenantID = tenantID
				gotName = name
				gotChannel = channelType
				gotConfig = config
				gotChatID = chatID
				return &entity.ChatChannel{
					ID:       "cc-1",
					TenantID: tenantID,
					Name:     name,
					Channel:  channelType,
					Config:   config,
					ChatID:   chatID,
					Status:   0,
				}, nil
			},
		},
	}

	router := gin.New()
	router.POST("/api/v1/chat-channels", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-1"})
		h.CreateChatChannel(c)
	})

	body := `{"name":"bot-a","channel":"dingtalk","config":{"locale":"zh"},"chat_id":"dialog-1"}`
	resp := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/api/v1/chat-channels", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	router.ServeHTTP(resp, req)

	if resp.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", resp.Code, resp.Body.String())
	}

	if gotTenantID != "tenant-1" || gotName != "bot-a" || gotChannel != "dingtalk" {
		t.Fatalf("service args tenant=%q name=%q channel=%q", gotTenantID, gotName, gotChannel)
	}
	if gotConfig["locale"] != "zh" {
		t.Fatalf("config=%v", gotConfig)
	}
	if gotChatID == nil || *gotChatID != "dialog-1" {
		t.Fatalf("chatID=%v", gotChatID)
	}

	var payload map[string]interface{}
	if err := json.Unmarshal(resp.Body.Bytes(), &payload); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if payload["code"] != float64(common.CodeSuccess) {
		t.Fatalf("payload=%v", payload)
	}
}

func TestChatChannelHandlerCreateInvalidRequestStopsEarly(t *testing.T) {
	gin.SetMode(gin.TestMode)

	called := false
	h := &ChatChannelHandler{
		chatChannelService: fakeChatChannelService{
			createFn: func(tenantID, name, channelType string, config entity.JSONMap, chatID *string) (*entity.ChatChannel, error) {
				called = true
				return nil, nil
			},
		},
	}

	router := gin.New()
	router.POST("/api/v1/chat-channels", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-1"})
		h.CreateChatChannel(c)
	})

	resp := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/api/v1/chat-channels", strings.NewReader(`{}`))
	req.Header.Set("Content-Type", "application/json")
	router.ServeHTTP(resp, req)

	if called {
		t.Fatal("service should not be called when request binding fails")
	}

	var payload map[string]interface{}
	if err := json.Unmarshal(resp.Body.Bytes(), &payload); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if payload["code"] != float64(common.CodeDataError) {
		t.Fatalf("payload=%v", payload)
	}
}

func TestChatChannelHandlerListSuccess(t *testing.T) {
	gin.SetMode(gin.TestMode)

	gotTenantID := ""
	var requestContext context.Context
	h := &ChatChannelHandler{
		chatChannelService: fakeChatChannelService{
			listFn: func(ctx context.Context, tenantID string) ([]*entity.ChatChannelListResponse, error) {
				gotTenantID = tenantID
				requestContext = ctx
				return []*entity.ChatChannelListResponse{
					{ID: "cc-1", Name: "bot-a", Channel: "dingtalk", Status: 1},
				}, nil
			},
		},
	}

	router := gin.New()
	router.GET("/api/v1/chat-channels", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-1"})
		h.ListChatChannel(c)
	})

	resp := httptest.NewRecorder()
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	req := httptest.NewRequestWithContext(ctx, http.MethodGet, "/api/v1/chat-channels", nil)
	router.ServeHTTP(resp, req)
	cancel()
	if requestContext == nil || !errors.Is(requestContext.Err(), context.Canceled) {
		t.Fatal("request cancellation did not reach channel service")
	}

	if gotTenantID != "tenant-1" {
		t.Fatalf("tenantID=%q", gotTenantID)
	}

	var payload map[string]interface{}
	if err := json.Unmarshal(resp.Body.Bytes(), &payload); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if payload["code"] != float64(common.CodeSuccess) {
		t.Fatalf("payload=%v", payload)
	}
}

func TestChatChannelHandlerListServiceError(t *testing.T) {
	gin.SetMode(gin.TestMode)

	h := &ChatChannelHandler{
		chatChannelService: fakeChatChannelService{
			listFn: func(ctx context.Context, tenantID string) ([]*entity.ChatChannelListResponse, error) {
				return nil, errors.New("db failed")
			},
		},
	}

	router := gin.New()
	router.GET("/api/v1/chat-channels", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-1"})
		h.ListChatChannel(c)
	})

	resp := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/api/v1/chat-channels", nil)
	router.ServeHTTP(resp, req)

	var payload map[string]interface{}
	if err := json.Unmarshal(resp.Body.Bytes(), &payload); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if payload["code"] != float64(common.CodeServerError) {
		t.Fatalf("payload=%v", payload)
	}
}

func TestChatChannelHandlerGetChatChannelUnauthorized(t *testing.T) {
	gin.SetMode(gin.TestMode)

	h := &ChatChannelHandler{
		chatChannelService: fakeChatChannelService{
			getFn: func(userID, channelID string) (*entity.ChatChannel, common.ErrorCode, error) {
				return nil, common.CodeAuthenticationError, errors.New("no authorization")
			},
		},
	}

	router := gin.New()
	router.GET("/api/v1/chat-channels/:channel_id", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-1"})
		h.GetChatChannel(c)
	})

	resp := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/api/v1/chat-channels/cc-1", nil)
	router.ServeHTTP(resp, req)

	var payload map[string]interface{}
	if err := json.Unmarshal(resp.Body.Bytes(), &payload); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if payload["code"] != float64(common.CodeAuthenticationError) {
		t.Fatalf("payload=%v", payload)
	}
	if payload["data"] != false {
		t.Fatalf("payload=%v", payload)
	}
}

func TestChatChannelHandlerUpdateChatChannelUnwrapsData(t *testing.T) {
	gin.SetMode(gin.TestMode)

	var gotReq map[string]interface{}
	h := &ChatChannelHandler{
		chatChannelService: fakeChatChannelService{
			updateFn: func(userID, channelID string, req map[string]interface{}) (*entity.ChatChannel, common.ErrorCode, error) {
				gotReq = req
				return &entity.ChatChannel{ID: channelID, TenantID: userID, Name: "new-name"}, common.CodeSuccess, nil
			},
		},
	}

	router := gin.New()
	router.PATCH("/api/v1/chat-channels/:channel_id", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-1"})
		h.UpdateChatChannel(c)
	})

	resp := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPatch, "/api/v1/chat-channels/cc-1", strings.NewReader(`{"data":{"name":"new-name"}}`))
	req.Header.Set("Content-Type", "application/json")
	router.ServeHTTP(resp, req)

	if gotReq["name"] != "new-name" {
		t.Fatalf("req=%v", gotReq)
	}
}

func TestChatChannelHandlerDeleteChatChannelSuccess(t *testing.T) {
	gin.SetMode(gin.TestMode)

	var gotUserID, gotChannelID string
	h := &ChatChannelHandler{
		chatChannelService: fakeChatChannelService{
			deleteFn: func(userID, channelID string) (bool, common.ErrorCode, error) {
				gotUserID = userID
				gotChannelID = channelID
				return true, common.CodeSuccess, nil
			},
		},
	}

	router := gin.New()
	router.DELETE("/api/v1/chat-channels/:channel_id", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-1"})
		h.DeleteChatChannel(c)
	})

	resp := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodDelete, "/api/v1/chat-channels/cc-1", nil)
	router.ServeHTTP(resp, req)

	if gotUserID != "tenant-1" || gotChannelID != "cc-1" {
		t.Fatalf("userID=%q channelID=%q", gotUserID, gotChannelID)
	}

	var payload map[string]interface{}
	if err := json.Unmarshal(resp.Body.Bytes(), &payload); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if payload["code"] != float64(common.CodeSuccess) {
		t.Fatalf("payload=%v", payload)
	}
	if payload["data"] != true {
		t.Fatalf("payload=%v", payload)
	}
}

func TestChatChannelHandlerRejectsAmbiguousCreate(t *testing.T) {
	gin.SetMode(gin.TestMode)
	h := NewChatChannelHandler(fakeChatChannelService{createFn: func(string, string, string, entity.JSONMap, *string) (*entity.ChatChannel, error) {
		t.Fatal("invalid request reached service")
		return nil, nil
	}})
	router := gin.New()
	router.POST("/chat-channels", func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "owner"})
		h.CreateChatChannel(c)
	})
	for _, body := range []string{
		`{"name":"bot","channel":"wecom","config":{},"tenant_id":"other"}`,
		`{"name":"bot","channel":"wecom","config":{},"status":1}`,
		`{"name":"bot","channel":"wecom","config":{}} {}`,
		`{"name":"bot","channel":"wecom","config":null}`,
		`{"data":{"name":"bot","channel":"wecom","config":{}}}`,
	} {
		resp := httptest.NewRecorder()
		router.ServeHTTP(resp, httptest.NewRequest(http.MethodPost, "/chat-channels", strings.NewReader(body)))
		var result struct{ Code common.ErrorCode }
		if json.Unmarshal(resp.Body.Bytes(), &result) != nil || result.Code != common.CodeDataError {
			t.Fatal("expected data error")
		}
	}
}

func TestChatChannelHandlerDoesNotEchoDriverErrors(t *testing.T) {
	driverError := errors.New("sensitive database details")
	for _, code := range []common.ErrorCode{common.CodeServerError, common.CodeDataError, common.CodeAuthenticationError} {
		if strings.Contains(chatChannelErrMsg(code, driverError), driverError.Error()) {
			t.Fatal("driver error escaped")
		}
	}
}

func (f fakeChatChannelService) ChannelStatus(ctx context.Context, actor, id string, generation int) (map[string]any, common.ErrorCode, error) {
	if f.statusFn == nil {
		return nil, common.CodeServerError, errors.New("unexpected status call")
	}
	return f.statusFn(ctx, actor, id, generation)
}

func TestChatChannelRuntimeAndPrivatePairing(t *testing.T) {
	calls := 0
	h := NewChatChannelHandler(fakeChatChannelService{statusFn: func(ctx context.Context, actor, id string, gen int) (map[string]any, common.ErrorCode, error) {
		if actor != "owner" || id != "chan" {
			t.Fatal("wrong actor or channel")
		}
		calls++
		if gen == 2 {
			return nil, common.CodeServerError, errors.New("do-not-echo")
		}
		return map[string]any{"status": "waiting", "generation": gen}, common.CodeSuccess, nil
	}})
	r := gin.New()
	r.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "owner"}) })
	r.GET("/:channel_id/runtime", h.GetChatChannelRuntime)
	r.GET("/:channel_id/pairing", h.GetPairing)
	for _, tc := range []struct {
		path       string
		want       common.ErrorCode
		generation int
	}{
		{"runtime?generation=3", common.CodeSuccess, 0},
		{"pairing?binding_id=chan&generation=3", common.CodeSuccess, 3},
		{"pairing?binding_id=chan&generation=2", common.CodeServerError, 0},
		{"pairing?binding_id=other&generation=1", common.CodeDataError, 0},
		{"pairing?binding_id=chan&generation=1&generation=2", common.CodeDataError, 0},
		{"pairing?binding_id=chan", common.CodeDataError, 0},
	} {
		res := httptest.NewRecorder()
		r.ServeHTTP(res, httptest.NewRequest("GET", "/chan/"+tc.path, nil))
		var payload map[string]any
		if res.Header().Get("Cache-Control") != "private, no-store" || json.Unmarshal(res.Body.Bytes(), &payload) != nil || payload["code"] != float64(tc.want) || strings.Contains(res.Body.String(), "do-not-echo") {
			t.Fatal(tc.path, res.Body.String())
		}
		if tc.want == common.CodeSuccess && payload["data"].(map[string]any)["generation"] != float64(tc.generation) {
			t.Fatal(tc.path)
		}
	}
	if calls != 3 {
		t.Fatal(calls)
	}
}
