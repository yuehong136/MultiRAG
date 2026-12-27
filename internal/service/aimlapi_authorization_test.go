package service

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/testsupport"
)

func TestAIMLAPIConfiguration(t *testing.T) {
	for _, name := range []string{"SOURCE", "PARTNER_ID", "APP_URL", "VERIFICATION_BASE_URL", "PARTNER_NAME", "REQUESTED_USD_LIMIT_MINOR"} {
		t.Setenv("AIMLAPI_"+name, "")
	}
	if _, ok := loadAIMLAPIConfig(); ok {
		t.Fatal("missing partner must disable authorization")
	}
	t.Setenv("AIMLAPI_PARTNER_ID", " example ")
	cfg, ok := loadAIMLAPIConfig()
	if !ok || cfg.appURL != "https://app.aimlapi.com" || cfg.attribution.PartnerID != "example" || cfg.attribution.Source != "agent/multirag" || cfg.partnerName != "MultiRAG" || cfg.usdLimit != 1000 {
		t.Fatal("default configuration")
	}
	for _, bad := range []string{"unsafe\nvalue", "x?redirect=other", "a header", "&bad"} {
		t.Setenv("AIMLAPI_SOURCE", bad)
		if _, ok := loadAIMLAPIConfig(); ok {
			t.Fatal("invalid attribution enabled")
		}
	}
	t.Setenv("AIMLAPI_SOURCE", "")
	for _, raw := range []string{"/", "http://remote.invalid", "http://127.0.0.1.evil", "https://bad:secret@example.org", "https://host:99999", "https://host:0", "https://host?", "https://host/path#x", "//example.org", "ftp://127.0.0.1", "https://", "http://[::2]"} {
		t.Setenv("AIMLAPI_APP_URL", raw)
		if _, ok := loadAIMLAPIConfig(); ok {
			t.Error("accepted a non-trusted URL")
		}
	}
	for _, raw := range []string{"http://localhost:3000", "http://[::1]:80", "https://example.org/api"} {
		t.Setenv("AIMLAPI_APP_URL", raw+"/")
		if cfg, ok := loadAIMLAPIConfig(); !ok || cfg.appURL != raw {
			t.Error("rejected trusted URL")
		}
	}
	t.Setenv("AIMLAPI_VERIFICATION_BASE_URL", "/")
	if _, ok := loadAIMLAPIConfig(); ok {
		t.Error("invalid configured verification origin")
	}
	t.Setenv("AIMLAPI_VERIFICATION_BASE_URL", "https://aimlapi.com.example.org")
	if _, ok := loadAIMLAPIConfig(); ok {
		t.Fatal("untrusted browser URL")
	}
	t.Setenv("AIMLAPI_VERIFICATION_BASE_URL", "https://aimlapi.com/")
	for raw, want := range map[string]int{"0": 0, "2147483647": 2147483647, "2147483648": 1000, "-1": 1000, "1.1": 1000, "bad": 1000} {
		t.Setenv("AIMLAPI_REQUESTED_USD_LIMIT_MINOR", raw)
		if cfg, ok := loadAIMLAPIConfig(); !ok || cfg.usdLimit != want {
			t.Errorf("limit %s", raw)
		}
	}
	for _, v := range []any{json.Number("0"), json.Number("61"), json.Number("2.5"), "100", true, nil} {
		if aimlapiNumber(v, 1, 60, 5) != 5 {
			t.Errorf("unsafe interval %v", v)
		}
	}
	if !aimlapiRequestID.MatchString(strings.Repeat("a", 256)) {
		t.Fatal("request ID boundary")
	}
	for _, id := range []string{"", "x:poll", "a&b", "aa#", "\n", strings.Repeat("a", 257)} {
		if result, code := PollAIMLAPIAuthorization(t.Context(), "caller", id); result != nil || code != common.CodeBadRequest {
			t.Errorf("invalid request ID accepted")
		}
	}
}

func TestAIMLAPIGrantResponse(t *testing.T) {
	for raw, want := range map[string]string{" ReJected ": "denied", "denied": "denied", "EXPIRED": "expired", "cancelled": "cancelled", "canceled": "cancelled"} {
		result, code := aimlapiPollResult(map[string]any{"status": raw, "api_key": "not-returned"})
		if code != common.CodeSuccess || result["status"] != want || len(result) != 1 {
			t.Errorf("terminal %s", raw)
		}
	}
	for _, name := range []string{"apiKey", "api_key", "access_token", "key"} {
		result, code := aimlapiPollResult(map[string]any{name: "sample", "other": "private"})
		if code != common.CodeSuccess || result["status"] != "ready" || result["api_key"] != "sample" || len(result) != 2 {
			t.Errorf("key variant %s", name)
		}
	}
	for _, key := range []any{"", "not valid", "\n", "control\u0000", "x\u2003", "x\uFEFF", strings.Repeat("x", 4097), false, 24} {
		if result, code := aimlapiPollResult(map[string]any{"apiKey": key}); code != common.CodeBadRequest || result != nil {
			t.Error("malformed key accepted")
		}
	}
	for _, status := range []string{"ready", "pending", "unknown", ""} {
		result, code := aimlapiPollResult(map[string]any{"status": status})
		if code != common.CodeSuccess || result["status"] != "pending" || len(result) != 1 {
			t.Errorf("missing key status %s", status)
		}
	}
}

func TestAIMLAPITransport(t *testing.T) {
	for _, body := range []string{"", "not json", "[]", "null", "{}{}", "{} trailing", strings.Repeat(" ", 64<<10) + "{}"} {
		provider := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, _ = w.Write([]byte(body))
		}))
		cfg := aimlapiConfig{appURL: provider.URL}
		if result, code := cfg.post(t.Context(), "token", nil); code != common.CodeBadRequest || result != nil {
			t.Error("invalid response accepted")
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	provider := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { t.Error("unexpected network request") }))
	cfg := aimlapiConfig{appURL: provider.URL}
	if result, code := cfg.post(ctx, "token", nil); code != common.CodeServerError || result != nil {
		t.Error("cancellation ignored")
	}
}
