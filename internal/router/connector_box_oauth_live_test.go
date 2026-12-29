package router

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/redis/go-redis/v9"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

type boxTokenTransport struct{}

func (boxTokenTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.String() != "https://api.box.com/oauth2/token" || req.Method != "POST" || req.ParseForm() != nil || req.PostForm.Get("code") != "scratch-code" {
		return nil, context.Canceled
	}
	return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"access_token":"scratch-access","refresh_token":"scratch-refresh"}`))}, nil
}

func TestBoxOAuthRegisteredRoutes(t *testing.T) {
	f := newChatRESTFixture(t)
	connectors := service.NewConnectorService()
	connectors.SetConnectorOAuthService(service.NewConnectorOAuthService(service.NewConnectorOAuthRedisStore(f.Redis), service.ConnectorOAuthConfig{
		BoxRedirectURI: "https://app.invalid/api/v1/connectors/box/oauth/web/callback",
		HTTPClient:     &http.Client{Transport: boxTokenTransport{}},
	}))
	f.router.connectorHandler = handler.NewConnectorHandler(connectors, service.NewUserService())
	app := gin.New()
	f.router.Setup(app)
	srv := testsupport.NewHTTP(t, app)
	const path = "/api/v1/connectors/box/oauth/web/"
	request := func(method, path, token, body string) string {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), method, srv.URL+path, strings.NewReader(body))
		if err != nil {
			t.Fatal("request")
		}
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		req.Header.Set("Content-Type", "application/json")
		resp, err := srv.Client().Do(req)
		if err != nil {
			t.Fatal("HTTP failed")
		}
		defer resp.Body.Close()
		if token == "" && method == "POST" {
			if resp.StatusCode != 401 {
				t.Fatalf("missing authentication got %d", resp.StatusCode)
			}
			return ""
		}
		raw, err := io.ReadAll(resp.Body)
		if err != nil || resp.StatusCode != 200 || resp.Header.Get("Cache-Control") != "no-store" {
			t.Fatalf("OAuth %s status=%d", method, resp.StatusCode)
		}
		if method == "GET" && (!strings.HasPrefix(resp.Header.Get("Content-Type"), "text/html") || resp.Header.Get("Referrer-Policy") != "no-referrer" || strings.Contains(string(raw), "scratch-")) {
			t.Fatal("unsafe popup")
		}
		return string(raw)
	}
	post := func(endpoint, token, body string, want common.ErrorCode) map[string]any {
		t.Helper()
		raw := request("POST", path+endpoint, token, body)
		var result struct {
			Code *common.ErrorCode
			Data map[string]any
		}
		if json.Unmarshal([]byte(raw), &result) != nil || result.Code == nil || *result.Code != want || strings.Contains(raw, "user_id") {
			t.Fatalf("unexpected %s response, expected code %d", endpoint, want)
		}
		return result.Data
	}
	request("POST", path+"start", "", "{}")
	request("POST", path+"result", "", "{}")
	post("start", f.jwt, "[]", common.CodeBadRequest)
	post("result", f.jwt, "{}", common.CodeArgumentError)

	data := post("start", f.jwt, `{"client_id":"scratch-client","client_secret":"scratch-private"}`, common.CodeSuccess)
	state := data["flow_id"].(string)
	stateKey, resultKey := service.ConnectorOAuthStateKey("box", state), service.ConnectorOAuthResultKey("box", state)
	keys := []string{stateKey, resultKey}
	f.Journal.Event("reserve-box-keys", map[string]any{"keys": keys})
	t.Cleanup(func() {
		ctx := context.Background()
		reader := redis.NewClient(f.Redis.Options())
		defer reader.Close()
		left, err := reader.Exists(ctx, keys...).Result()
		if err != nil || left != 0 {
			reader.Del(ctx, keys...)
			t.Error("unconsumed OAuth keys")
		}
		f.Journal.Event("cleanup-box-keys", map[string]any{"keys": keys, "remaining": left, "confirmed": err == nil && left == 0})
	})
	body := `{"flow_id":"` + state + `"}`
	post("result", f.jwt, body, common.CodeRunning)
	query := "?state=" + state + "&code=scratch-code"
	for _, source := range []string{"box", "gmail", "google-drive"} {
		resp, err := srv.Client().Get(srv.URL + "/connectors/" + source + "/oauth/web/callback" + query)
		if err != nil {
			t.Fatal("unregistered callback request failed")
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusNotFound {
			t.Fatalf("unregistered %s callback status %d", source, resp.StatusCode)
		}
	}
	if f.Redis.Exists(t.Context(), stateKey).Val() != 1 || f.Redis.Exists(t.Context(), resultKey).Val() != 0 {
		t.Fatal("unregistered callback changed OAuth state")
	}
	url := path + "callback" + query
	if !strings.Contains(request("GET", url+"&code=duplicate", "", ""), `"status":"error"`) || !strings.Contains(request("GET", url, "", ""), `"status":"success"`) || !strings.Contains(request("GET", url, "", ""), `"status":"error"`) {
		t.Fatal("callback replay")
	}
	post("result", f.foreign, body, common.CodePermissionError)
	credentials := post("result", f.jwt, body, common.CodeSuccess)["credentials"].(map[string]any)
	if len(credentials) != 4 || credentials["refresh_token"] != "scratch-refresh" || credentials["client_secret"] != "scratch-private" {
		t.Fatal("incomplete Box credentials")
	}
	post("result", f.jwt, body, common.CodeRunning)
}

func TestBoxPrivateConfigUpdate(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.Connector{}); err != nil {
		t.Fatal(err)
	}
	connectors := service.NewConnectorService()
	for _, source := range []string{"box", "bigquery"} {
		cfg := entity.JSONMap{"credentials": "fixture-secret"}
		if source == "bigquery" {
			cfg["rdbms_sync_scopes"] = "forged"
		}
		created, code, err := connectors.CreateConnector(t.Context(), f.owner, &service.CreateConnectorRequest{Name: source, Source: source, Config: cfg})
		if code != common.CodeSuccess || err != nil {
			t.Fatal("create")
		}
		var before entity.Connector
		if f.DB.Where("id = ?", created.ID).Take(&before).Error != nil || before.Config["rdbms_sync_scopes"] != nil {
			t.Fatal("user-controlled cursor")
		}
		if source == "bigquery" {
			before.Config["rdbms_sync_scopes"] = "worker-owned"
			if err := f.DB.Model(&before).Update("config", before.Config).Error; err != nil {
				t.Fatal(err)
			}
		}
		edit := entity.JSONMap{"page_size": 20}
		if source == "bigquery" {
			edit["rdbms_sync_scopes"] = "forged"
		}
		result, code, err := connectors.UpdateConnector(t.Context(), created.ID, f.owner, service.UpdateConnectorRequest{Config: edit})
		raw, _ := json.Marshal(result)
		if err != nil || code != common.CodeSuccess || strings.Contains(string(raw), "fixture-secret") || edit["credentials"] != nil {
			t.Fatal("private configuration returned")
		}
		var stored entity.Connector
		if err := f.DB.Where("id = ?", created.ID).Take(&stored).Error; err != nil || stored.Config["credentials"] != "fixture-secret" || before.Config["rdbms_sync_scopes"] != stored.Config["rdbms_sync_scopes"] {
			t.Fatal("protected fields lost")
		}
	}
}
