package service

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"

	"github.com/redis/go-redis/v9"

	"multirag/internal/common"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity/models"
	"multirag/internal/utility"
)

const (
	aimlapiGrantPrefix     = "multirag:aimlapi:grant:"
	aimlapiVerificationURL = "https://aimlapi.com"
	aimlapiTimeout         = 15 * time.Second
)

var aimlapiRequestID = regexp.MustCompile("^[a-zA-Z0-9_-]{1,256}$")

// The Python and Go routes share the same short-lived grant in Redis.
type aimlapiGrant struct {
	UserID     string `json:"user_id"`
	DeviceCode string `json:"device_code"`
	PartnerID  string `json:"partner_id"`
	Source     string `json:"source"`
	AppURL     string `json:"app_url"`
}

type aimlapiConfig struct {
	appURL, partnerName string
	attribution         models.AIMLAPIAttribution
	usdLimit            int
}

func aimlapiNumber(value any, minimum, maximum, fallback int) int {
	var raw string
	switch v := value.(type) {
	case json.Number:
		raw = v.String()
	case string:
		raw = strings.TrimSpace(v)
	default:
		return fallback
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n < minimum || n > maximum {
		return fallback
	}
	return n
}

func loadAIMLAPIConfig() (aimlapiConfig, bool) {
	a, err := models.LoadAIMLAPIAttribution()
	if err != nil {
		return aimlapiConfig{}, false
	}
	cfg := aimlapiConfig{
		appURL:      strings.TrimSpace(os.Getenv("AIMLAPI_APP_URL")),
		attribution: a,
		partnerName: strings.TrimSpace(os.Getenv("AIMLAPI_PARTNER_NAME")),
		usdLimit:    aimlapiNumber(os.Getenv("AIMLAPI_REQUESTED_USD_LIMIT_MINOR"), 0, 2147483647, 1000),
	}
	verification := strings.TrimSpace(os.Getenv("AIMLAPI_VERIFICATION_BASE_URL"))
	if cfg.attribution.PartnerID == "" || (verification != "" && strings.TrimRight(verification, "/") != aimlapiVerificationURL) {
		return aimlapiConfig{}, false
	}
	if cfg.partnerName == "" {
		cfg.partnerName = "MultiRAG"
	}
	if cfg.appURL == "" {
		cfg.appURL = "https://app.aimlapi.com"
	}
	cfg.appURL = strings.TrimRight(cfg.appURL, "/")
	u, err := url.Parse(cfg.appURL)
	if err != nil || u.Hostname() == "" || u.User != nil || strings.ContainsAny(cfg.appURL, "?#\\") || strings.HasSuffix(u.Host, ":") {
		return aimlapiConfig{}, false
	}
	if port := u.Port(); port != "" && aimlapiNumber(port, 1, 65535, 0) == 0 {
		return aimlapiConfig{}, false
	}
	local := strings.EqualFold(u.Hostname(), "localhost") || net.ParseIP(u.Hostname()).IsLoopback()
	return cfg, u.Scheme == "https" || (u.Scheme == "http" && local)
}

// Never forward an upstream error, response body or redirect to the caller.
func (cfg aimlapiConfig) post(ctx context.Context, path string, payload map[string]any) (map[string]any, common.ErrorCode) {
	raw, err := json.Marshal(payload)
	if err != nil {
		return nil, common.CodeServerError
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, cfg.appURL+"/v3/agent-auth/"+path, bytes.NewReader(raw))
	if err != nil {
		return nil, common.CodeServerError
	}
	req.Header.Set("Content-Type", "application/json")
	cfg.attribution.SetHeaders(req.Header)
	client := http.Client{Timeout: aimlapiTimeout, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		return nil, common.CodeServerError
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusCreated {
		return nil, common.CodeBadRequest
	}
	const maxSize = 64 << 10
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxSize+1))
	if err != nil {
		return nil, common.CodeServerError
	}
	var result map[string]any
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	if len(body) > maxSize || decoder.Decode(&result) != nil || result == nil || decoder.Decode(new(any)) != io.EOF {
		return nil, common.CodeBadRequest
	}
	return result, common.CodeSuccess
}

func aimlapiStatus(status string) map[string]any { return map[string]any{"status": status} }

func StartAIMLAPIAuthorization(ctx context.Context, userID string) (map[string]any, common.ErrorCode) {
	if userID == "" {
		return nil, common.CodeBadRequest
	}
	cfg, ok := loadAIMLAPIConfig()
	if !ok {
		return aimlapiStatus("disabled"), common.CodeSuccess
	}
	store := redisengine.Get()
	if store == nil {
		return nil, common.CodeServerError
	}
	result, code := cfg.post(ctx, "authorizations", map[string]any{
		"partnerId": cfg.attribution.PartnerID, "partnerName": cfg.partnerName, "agentName": "MultiRAG",
		"returnUrl": aimlapiVerificationURL, "requestedUsdLimitMinor": cfg.usdLimit,
	})
	if code != common.CodeSuccess {
		return nil, code
	}
	requestID, _ := result["requestId"].(string)
	deviceCode, _ := result["deviceCode"].(string)
	if !aimlapiRequestID.MatchString(requestID) || strings.TrimSpace(deviceCode) == "" {
		return nil, common.CodeBadRequest
	}
	expiresIn := aimlapiNumber(result["expiresIn"], 1, 3600, 900)
	grant, err := json.Marshal(aimlapiGrant{UserID: userID, DeviceCode: deviceCode, PartnerID: cfg.attribution.PartnerID, Source: cfg.attribution.Source, AppURL: cfg.appURL})
	if err != nil {
		return nil, common.CodeServerError
	}
	saved, err := store.GetClient().SetNX(ctx, aimlapiGrantPrefix+requestID, grant, time.Duration(expiresIn)*time.Second).Result()
	if err != nil {
		return nil, common.CodeServerError
	}
	if !saved {
		return nil, common.CodeBadRequest
	}
	return map[string]any{
		"request_id":                requestID,
		"verification_uri":          aimlapiVerificationURL + "/agent/authorize?" + url.Values{"request": {requestID}, "source": {cfg.attribution.Source}}.Encode(),
		"interval":                  aimlapiNumber(result["interval"], 1, 60, 5),
		"expires_in":                expiresIn,
		"requested_usd_limit_minor": cfg.usdLimit,
	}, common.CodeSuccess
}

func aimlapiPollResult(data map[string]any) (map[string]any, common.ErrorCode) {
	status, _ := data["status"].(string)
	switch strings.ToLower(strings.TrimSpace(status)) {
	case "rejected", "denied":
		return aimlapiStatus("denied"), common.CodeSuccess
	case "cancelled", "canceled":
		return aimlapiStatus("cancelled"), common.CodeSuccess
	case "expired":
		return aimlapiStatus("expired"), common.CodeSuccess
	}
	for _, name := range []string{"apiKey", "api_key", "access_token", "key"} {
		if data[name] == nil {
			continue
		}
		key, ok := data[name].(string)
		if !ok || key == "" || len(key) > 4096 || strings.IndexFunc(key, func(r rune) bool { return r == '\uFEFF' || unicode.IsSpace(r) || unicode.IsControl(r) }) >= 0 {
			return nil, common.CodeBadRequest
		}
		return map[string]any{"status": "ready", "api_key": key}, common.CodeSuccess
	}
	return aimlapiStatus("pending"), common.CodeSuccess
}

// A late response must not claim a replacement grant or unlock a newer poll.
const aimlapiReleasePoll = `if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0`

const aimlapiConsumeGrant = `if redis.call("GET", KEYS[1]) == ARGV[1] and redis.call("GET", KEYS[2]) == ARGV[2] then
    return redis.call("DEL", KEYS[1])
end
return 0`

func PollAIMLAPIAuthorization(ctx context.Context, userID, requestID string) (map[string]any, common.ErrorCode) {
	if userID == "" || !aimlapiRequestID.MatchString(requestID) {
		return nil, common.CodeBadRequest
	}
	store := redisengine.Get()
	if store == nil {
		return nil, common.CodeServerError
	}
	r := store.GetClient()
	key := aimlapiGrantPrefix + requestID
	raw, err := r.Get(ctx, key).Result()
	if errors.Is(err, redis.Nil) {
		return aimlapiStatus("expired"), common.CodeSuccess
	}
	if err != nil {
		return nil, common.CodeServerError
	}
	var grant aimlapiGrant
	cfg, ok := loadAIMLAPIConfig()
	if !ok || json.Unmarshal([]byte(raw), &grant) != nil || grant.UserID != userID || grant.PartnerID != cfg.attribution.PartnerID ||
		grant.AppURL != cfg.appURL || grant.Source != cfg.attribution.Source || strings.TrimSpace(grant.DeviceCode) == "" {
		return nil, common.CodeBadRequest
	}
	lock, token := key+":poll", utility.GenerateUUID()
	acquired, err := r.SetNX(ctx, lock, token, 2*aimlapiTimeout).Result()
	if err != nil {
		return nil, common.CodeServerError
	}
	if !acquired {
		return aimlapiStatus("pending"), common.CodeSuccess
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 2*time.Second)
		defer cancel()
		// The TTL also releases the lease if Redis is unavailable on exit.
		r.Eval(cleanup, aimlapiReleasePoll, []string{lock}, token)
	}()
	latest, err := r.Get(ctx, key).Result()
	if err != nil && !errors.Is(err, redis.Nil) {
		return nil, common.CodeServerError
	}
	if latest != raw {
		return aimlapiStatus("expired"), common.CodeSuccess
	}
	result, code := cfg.post(ctx, "token", map[string]any{
		"partnerId": cfg.attribution.PartnerID, "deviceCode": grant.DeviceCode, "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
	})
	if code != common.CodeSuccess {
		return nil, code
	}
	response, code := aimlapiPollResult(result)
	if code != common.CodeSuccess || response["status"] == "pending" {
		return response, code
	}
	consumed, err := r.Eval(ctx, aimlapiConsumeGrant, []string{key, lock}, raw, token).Int64()
	if err != nil {
		return nil, common.CodeServerError
	}
	if consumed != 1 {
		return aimlapiStatus("expired"), common.CodeSuccess
	}
	return response, common.CodeSuccess
}
