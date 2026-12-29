package router

import (
	"encoding/json"
	"io"
	"net/http"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"

	redisengine "multirag/internal/engine/redis"
	"multirag/internal/testsupport"
)

func TestAIMLAPIAuthorizationScratch(t *testing.T) {
	f := newChatRESTFixture(t)
	ctx := t.Context()
	if redisengine.Get() != nil || redisengine.InitWithConfig(t.Context(), f.Config.Redis) != nil {
		t.Fatal("isolated Redis required")
	}
	t.Cleanup(func() {
		if redisengine.Close() != nil {
			t.Error("close authorization Redis")
		}
	})
	app := gin.New()
	f.router.Setup(app)
	api := testsupport.NewHTTP(t, app)
	requestID := f.Prefix + "_req-1"
	grant := "multirag:aimlapi:grant:" + requestID
	lock := grant + ":poll"
	f.Journal.Event("reserve-aimlapi-keys", map[string]any{"keys": []string{grant, lock}})
	var starts, polls atomic.Int32
	var mode atomic.Value
	mode.Store("success")
	entered, release := make(chan struct{}, 1), make(chan struct{})
	const device = "private-device-code"
	const private = "private-test-credential"
	provider := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if r.Header.Get("X-AIMLAPI-Source") != "agent/team+dev" || r.Header.Get("X-AIMLAPI-Partner-ID") != "fixture" {
			t.Error("device attribution")
		}
		if r.Method != "POST" || r.URL.RawQuery != "" || r.Header.Get("Authorization") != "" || r.Header.Get("Content-Type") != "application/json" ||
			json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("unsafe device request")
			w.WriteHeader(400)
			return
		}
		switch r.URL.Path {
		case "/v3/agent-auth/authorizations":
			starts.Add(1)
			want := map[string]any{"partnerId": "fixture", "partnerName": "Fixture Partner", "agentName": "MultiRAG", "returnUrl": "https://aimlapi.com", "requestedUsdLimitMinor": float64(0)}
			if !reflect.DeepEqual(body, want) {
				t.Error("untrusted start fields")
			}
			w.WriteHeader(http.StatusCreated)
			switch mode.Load().(string) {
			case "missing-code":
				_ = json.NewEncoder(w).Encode(map[string]any{"requestId": requestID})
				return
			case "bad-request-id":
				_ = json.NewEncoder(w).Encode(map[string]any{"requestId": requestID + "&redirect=bad", "deviceCode": device})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"requestId": requestID, "deviceCode": device, "verificationUri": "https://untrusted.invalid", "expiresIn": "120", "interval": 3})
		case "/v3/agent-auth/token":
			polls.Add(1)
			if !reflect.DeepEqual(body, map[string]any{"partnerId": "fixture", "deviceCode": device, "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}) {
				t.Error("untrusted poll fields")
			}
			switch mode.Load().(string) {
			case "redirect":
				http.Redirect(w, r, "/untrusted", http.StatusTemporaryRedirect)
				return
			case "failure":
				http.Error(w, private, 502)
				return
			case "pending":
				_, _ = io.WriteString(w, `{"status":"ready"}`)
				return
			case "deny":
				_, _ = io.WriteString(w, `{"status":"rejected","key":"private-test-credential"}`)
				return
			case "wait":
				entered <- struct{}{}
				select {
				case <-release:
				case <-r.Context().Done():
					return
				}
			case "replace":
				if f.Redis.Set(r.Context(), lock, "new-owner", time.Minute).Err() != nil {
					t.Error("replace poll lock")
				}
			case "expire":
				if f.Redis.Del(r.Context(), grant).Err() != nil {
					t.Error("expire grant")
				}
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"access_token": private, "deviceCode": device})
		default:
			t.Error("unexpected provider path or redirect")
			w.WriteHeader(500)
		}
	}))
	t.Setenv("AIMLAPI_APP_URL", provider.URL+"/")
	t.Setenv("AIMLAPI_SOURCE", "agent/team+dev")
	t.Setenv("AIMLAPI_VERIFICATION_BASE_URL", "")
	t.Setenv("AIMLAPI_PARTNER_ID", "")
	t.Setenv("AIMLAPI_PARTNER_NAME", "Fixture Partner")
	t.Setenv("AIMLAPI_REQUESTED_USD_LIMIT_MINOR", "0")

	call := func(path, jwt, body string, want int) map[string]any {
		t.Helper()
		req, err := http.NewRequestWithContext(ctx, "POST", api.URL+"/api/v1/llm/aimlapi/authorize/"+path, strings.NewReader(body))
		if err != nil {
			t.Error("invalid request")
			return nil
		}
		req.Header.Set("Content-Type", "application/json")
		if jwt != "" {
			req.Header.Set("Authorization", "Bearer "+jwt)
		}
		resp, err := api.Client().Do(req)
		if err != nil {
			t.Error("request failed")
			return nil
		}
		defer resp.Body.Close()
		raw, err := io.ReadAll(resp.Body)
		var envelope struct {
			Code *int
			Data map[string]any
		}
		status := http.StatusOK
		if want == 401 {
			status = http.StatusUnauthorized
		}
		if err != nil || resp.Header.Get("Cache-Control") != "no-store" || resp.StatusCode != status || json.Unmarshal(raw, &envelope) != nil || envelope.Code == nil || *envelope.Code != want {
			t.Errorf("unexpected %s response HTTP %d (want code %d)", path, resp.StatusCode, want)
			return nil
		}
		if strings.Contains(string(raw), device) || strings.Contains(string(raw), "untrusted.invalid") || (envelope.Data["status"] != "ready" && strings.Contains(string(raw), private)) {
			t.Error("leaked provider data")
		}
		return envelope.Data
	}
	pollBody := `{"request_id":"` + requestID + `"}`
	poll := func() map[string]any { return call("poll", f.jwt, pollBody, 0) }
	checkAbsent := func(keys ...string) {
		t.Helper()
		if n, err := f.Redis.Exists(ctx, keys...).Result(); err != nil || n != 0 {
			t.Fatal("unexpected surviving grant or lock")
		}
	}
	call("start", "", "{}", 401)
	call("poll", "", pollBody, 401)
	if call("start", f.jwt, "{}", 0)["status"] != "disabled" {
		t.Fatal("missing partner must disable start")
	}
	t.Setenv("AIMLAPI_PARTNER_ID", "fixture")
	call("start", f.jwt, `{"returnUrl":"arbitrary"}`, 400)
	call("start?override=invalid", f.jwt, "{}", 400)
	call("poll", f.jwt, `{"request_id":"x","request_id":"y"}`, 400)
	call("poll", f.jwt, `{"request_id":"x","deviceCode":"arbitrary"}`, 400)
	if poll()["status"] != "expired" || starts.Load() != 0 || polls.Load() != 0 {
		t.Fatal("unexpected outbound request")
	}
	for _, scenario := range []string{"missing-code", "bad-request-id"} {
		mode.Store(scenario)
		call("start", f.jwt, "{}", 400)
		checkAbsent(grant, lock)
	}
	mode.Store("success")
	expected := map[string]any{
		"request_id": requestID, "expires_in": float64(120), "interval": float64(3), "requested_usd_limit_minor": float64(0),
		"verification_uri": "https://aimlapi.com/agent/authorize?request=" + requestID + "&source=agent%2Fteam%2Bdev",
	}
	if !reflect.DeepEqual(call("start", f.jwt, "{}", 0), expected) {
		t.Fatal("unexpected browser contract")
	}
	call("start", f.foreign, "{}", 400)
	raw, err := f.Redis.Get(ctx, grant).Result()
	var saved map[string]string
	want := map[string]string{"source": "agent/team+dev", "partner_id": "fixture", "user_id": f.owner, "app_url": provider.URL, "device_code": device}
	if err != nil || json.Unmarshal([]byte(raw), &saved) != nil || !reflect.DeepEqual(saved, want) {
		t.Fatal("wrong saved grant or duplicate start replaced grant")
	}
	if ttl, err := f.Redis.TTL(ctx, grant).Result(); err != nil || ttl <= 0 || ttl > 120*time.Second {
		t.Fatal("invalid grant TTL")
	}
	call("poll", f.foreign, pollBody, 400)
	t.Setenv("AIMLAPI_SOURCE", "other")
	call("poll", f.jwt, pollBody, 400)
	t.Setenv("AIMLAPI_SOURCE", "agent/team+dev")
	t.Setenv("AIMLAPI_PARTNER_ID", "")
	call("poll", f.jwt, pollBody, 400)
	t.Setenv("AIMLAPI_PARTNER_ID", "changed")
	call("poll", f.jwt, pollBody, 400)
	t.Setenv("AIMLAPI_PARTNER_ID", "fixture")
	t.Setenv("AIMLAPI_APP_URL", provider.URL+"/changed")
	call("poll", f.jwt, pollBody, 400)
	t.Setenv("AIMLAPI_APP_URL", provider.URL)
	if polls.Load() != 0 {
		t.Fatal("unauthorized grant reached provider")
	}
	for _, scenario := range []string{"redirect", "failure"} {
		mode.Store(scenario)
		call("poll", f.jwt, pollBody, 400)
		checkAbsent(lock)
	}
	mode.Store("pending")
	if poll()["status"] != "pending" {
		t.Fatal("missing key delivered")
	}
	checkAbsent(lock)
	if latest, err := f.Redis.Get(ctx, grant).Result(); err != nil || latest != raw {
		t.Fatal("transient response consumed grant")
	}

	// The first request owns the token exchange until the provider answers.
	mode.Store("wait")
	done := make(chan map[string]any, 1)
	go func() { done <- poll() }()
	select {
	case <-entered:
	case <-time.After(5 * time.Second):
		close(release)
		t.Fatal("missing poll")
	}
	concurrent := poll()
	close(release)
	ready := <-done
	if concurrent["status"] != "pending" || !reflect.DeepEqual(ready, map[string]any{"status": "ready", "api_key": private}) || poll()["status"] != "expired" || polls.Load() != 4 {
		t.Fatal("poll must deliver exactly once")
	}
	checkAbsent(grant, lock)

	// Exercise a differently serialized grant such as one written by Python.
	formatted, err := json.MarshalIndent(want, "", " ")
	if err != nil {
		t.Fatal("serialize test grant")
	}
	for _, scenario := range []string{"deny", "expire", "replace"} {
		if err := f.Redis.Set(ctx, grant, formatted, time.Minute).Err(); err != nil {
			t.Fatal("install shared grant")
		}
		mode.Store(scenario)
		result := poll()
		status := "expired"
		if scenario == "deny" {
			status = "denied"
		}
		if !reflect.DeepEqual(result, map[string]any{"status": status}) {
			t.Fatalf("unexpected terminal status on %s", scenario)
		}
		if scenario == "replace" {
			if f.Redis.Get(ctx, lock).Val() != "new-owner" || f.Redis.Get(ctx, grant).Val() != string(formatted) {
				t.Fatal("lost lock consumed grant or released replacement")
			}
			if err := f.Redis.Del(ctx, grant, lock).Err(); err != nil {
				t.Fatal("cleanup replaced lock")
			}
		}
		checkAbsent(grant, lock)
	}
}
