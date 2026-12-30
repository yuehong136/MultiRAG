package service

import (
	"context"
	"encoding/json"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
)

func TestBoxWebOAuthCodeExchangeAndSingleConsumption(t *testing.T) {
	t.Setenv("BOX_WEB_OAUTH_REDIRECT_URI", "")
	var count atomic.Int32
	oauth, store := newConnectorOAuthTest(t, func(r *http.Request) (*http.Response, error) {
		count.Add(1)
		_, deadline := r.Context().Deadline()
		if !deadline || r.Method != "POST" || r.URL.String() != boxOAuthTokenURL || r.Header.Get("Content-Type") != "application/x-www-form-urlencoded" || r.Header.Get("Accept") != "application/json" || r.ParseForm() != nil ||
			len(r.PostForm) != 4 || r.PostForm.Get("grant_type") != "authorization_code" || r.PostForm.Get("code") != "test-code" || r.PostForm.Get("client_id") != "app" || r.PostForm.Get("client_secret") != "test-private" {
			t.Error("incorrect token request")
		}
		return connectorOAuthResponse(200, `{"access_token":"test-access","refresh_token":"test-refresh"}`), nil
	})
	s := &ConnectorService{oauth: oauth}
	ctx := t.Context()
	started, code, err := s.StartBoxWebOAuth(ctx, "owner", &StartBoxWebOAuthRequest{ClientID: "app", ClientSecret: "test-private"})
	if err != nil || code != common.CodeSuccess || started.ExpiresIn != 900 {
		t.Fatal("start")
	}
	u, err := url.Parse(started.AuthorizationURL)
	if err != nil || u.Scheme+"://"+u.Host+u.Path != boxOAuthAuthorizeURL || len(u.Query()) != 4 || u.Query().Get("client_id") != "app" || u.Query().Get("state") != started.FlowID || u.Query().Get("response_type") != "code" || u.Query().Get("redirect_uri") != "http://localhost:9384/api/v1/connectors/box/oauth/web/callback" {
		t.Fatal("authorization URL")
	}
	req := &PollBoxWebOAuthResultRequest{FlowID: started.FlowID}
	if _, code, _ := s.PollBoxWebOAuthResult(ctx, "owner", req); code != common.CodeRunning {
		t.Fatal("pending")
	}
	s.GoogleWebOAuthCallback(ctx, "box", started.FlowID, "", "test-code")
	var successes atomic.Int32
	var wg sync.WaitGroup
	for range 4 {
		wg.Go(func() {
			popup := s.BoxWebOAuthCallback(ctx, started.FlowID, "", "test-code")
			if strings.Contains(popup, "test-") || !strings.Contains(popup, "multirag-box-oauth") || !strings.Contains(popup, "Box authorization") || !strings.Contains(popup, "https://frontend.invalid") {
				t.Error("popup content")
			}
			if strings.Contains(popup, `"status":"success"`) {
				successes.Add(1)
			}
		})
	}
	wg.Wait()
	if count.Load() != 1 || successes.Load() != 1 {
		t.Fatal("callback was not single-use")
	}
	if _, code, _ := s.PollBoxWebOAuthResult(ctx, "foreign", req); code != common.CodePermissionError {
		t.Fatal("owner guard")
	}
	store.failConsume = true
	if _, code, _ := s.PollBoxWebOAuthResult(ctx, "owner", req); code != common.CodeServerError {
		t.Fatal("cache write failure ignored")
	}
	store.failConsume = false
	successes.Store(0)
	for range 4 {
		wg.Go(func() {
			result, code, err := s.PollBoxWebOAuthResult(ctx, "owner", req)
			if code == common.CodeRunning && result == nil {
				return
			}
			raw, _ := json.Marshal(result)
			if err != nil || code != common.CodeSuccess || result.Credentials != (boxWebOAuthCredentials{"app", "test-private", "test-access", "test-refresh"}) || strings.Contains(string(raw), "user_id") {
				t.Error("result")
				return
			}
			successes.Add(1)
		})
	}
	wg.Wait()
	if successes.Load() != 1 || len(store.values) != 0 {
		t.Fatal("credentials were not single-use")
	}
}

func TestBoxWebOAuthRejectsUnregisteredCallback(t *testing.T) {
	t.Setenv("BOX_WEB_OAUTH_REDIRECT_URI", "https://app.invalid/connectors/box/oauth/web/callback")
	oauth, store := newConnectorOAuthTest(t, nil)
	s := &ConnectorService{oauth: oauth}
	req := &StartBoxWebOAuthRequest{ClientID: "app", ClientSecret: "test-private"}
	if _, code, _ := s.StartBoxWebOAuth(t.Context(), "owner", req); code == common.CodeSuccess || len(store.values) != 0 {
		t.Fatal("unregistered callback created OAuth state")
	}
}

func TestBoxWebOAuthRejectsInvalidAndUnsafeResponses(t *testing.T) {
	t.Setenv("BOX_WEB_OAUTH_REDIRECT_URI", "https://app.invalid/api/v1/connectors/box/oauth/web/callback")
	ctx := t.Context()
	req := &StartBoxWebOAuthRequest{ClientID: "app", ClientSecret: "test-private"}
	oauth, store := newConnectorOAuthTest(t, nil)
	s := &ConnectorService{oauth: oauth}
	for _, bad := range []*StartBoxWebOAuthRequest{nil, {}, {ClientID: "app", ClientSecret: " "}, {ClientID: "app", ClientSecret: "private", RedirectURI: "https://other.invalid"}} {
		if _, code, _ := s.StartBoxWebOAuth(ctx, "owner", bad); code != common.CodeArgumentError {
			t.Fatal("accepted invalid request")
		}
	}
	store.failSet = true
	if _, code, _ := s.StartBoxWebOAuth(ctx, "owner", req); code != common.CodeServerError || len(store.values) != 0 {
		t.Fatal("failed write")
	}
	oauth.store = nil
	if _, code, _ := s.PollBoxWebOAuthResult(ctx, "owner", &PollBoxWebOAuthResultRequest{FlowID: strings.Repeat("a", 64)}); code != common.CodeServerError {
		t.Fatal("missing Redis")
	}
	for _, tc := range []struct {
		name   string
		status int
		body   string
	}{
		{"missing-refresh", 200, `{"access_token":"test-access"}`},
		{"duplicate", 200, `{"access_token":"test-access","refresh_token":"test-r","refresh_token":"test-x"}`},
		{"http", 403, `{"error":"test-private"}`},
		{"provider", 200, `{"error":"test-error","access_token":"test-access","refresh_token":"test-r"}`},
		{"oversize", 200, strings.Repeat("x", connectorOAuthLimit+1)},
		{"redirect", 307, ""},
		{"denied", 0, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			attempts := 0
			oauth, store := newConnectorOAuthTest(t, func(r *http.Request) (*http.Response, error) {
				attempts++
				if attempts > 1 || tc.status == 0 {
					return nil, context.Canceled
				}
				resp := connectorOAuthResponse(tc.status, tc.body)
				resp.Header.Set("Location", "https://other.invalid")
				return resp, nil
			})
			s := &ConnectorService{oauth: oauth}
			started, _, err := s.StartBoxWebOAuth(ctx, "owner", req)
			if err != nil {
				t.Fatal(err)
			}
			failure := ""
			if tc.status == 0 {
				failure = "test-denied"
			}
			popup := s.BoxWebOAuthCallback(ctx, started.FlowID, failure, "test-code")
			if !strings.Contains(popup, `"status":"error"`) || strings.Contains(popup, "test-") || len(store.values) != 0 || (tc.status == 0 && attempts != 0) || (tc.status != 0 && attempts != 1) {
				t.Fatal("unexpected result after failed grant")
			}
		})
	}
}
