//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package handler

import (
	"context"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"strconv"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/golang-jwt/jwt/v5"

	rediscli "multirag/internal/engine/redis"
)

const (
	bytesPerKB int64 = 1000
	bytesPerMB int64 = bytesPerKB * 1000

	webhookBodyMaxBytes int64 = 10 * bytesPerMB

	// webhookRateLimitTimeout is the redis call timeout used for the
	// strict token-bucket lookup. Short on purpose — a security gate
	// must not stall the request thread.
	webhookRateLimitTimeout = 500 * time.Millisecond

	jwtReservedClaims = "exp,sub,aud,iss,nbf,iat"
)

// Omitted policy and implicit anonymous access have one public failure.
var errWebhookSecurityRequired = errors.New("webhook security is required. Set allow_anonymous to true to permit unauthenticated webhooks.")

func validateWebhookSecurity(
	securityCfg map[string]any,
	c *gin.Context,
	canvasID string,
) error {
	if err := validateMaxBodySize(c, securityCfg); err != nil {
		return err
	}
	if err := validateIPWhitelist(c, securityCfg); err != nil {
		return err
	}
	// Reject an implicit anonymous policy before consulting Redis. The
	// absence of authorization must not depend on the rate limiter.
	authType, configured := securityCfg["auth_type"]
	anonymous := !configured || authType == "none"
	if anonymous {
		if err := validateAuth(c, securityCfg); err != nil {
			return err
		}
	}
	if err := validateRateLimit(canvasID, securityCfg); err != nil {
		return err
	}
	if anonymous {
		return nil
	}
	return validateAuth(c, securityCfg)
}

func validateMaxBodySize(c *gin.Context, cfg map[string]any) error {
	limit, err := parseMaxBodySize(cfg)
	if err != nil {
		return err
	}
	if limit <= 0 {
		return nil
	}
	contentLength := c.Request.ContentLength
	if contentLength < 0 {
		contentLength = 0
	}
	if contentLength > limit {
		return fmt.Errorf("request body too large: %d > %d", contentLength, limit)
	}
	return nil
}

func parseMaxBodySize(cfg map[string]any) (int64, error) {
	raw, ok := cfg["max_body_size"].(string)
	if !ok || raw == "" {
		return 0, nil
	}
	sizeStr := strings.ToLower(strings.TrimSpace(raw))
	var limit int64
	switch {
	case strings.HasSuffix(sizeStr, "kb"):
		n, err := strconv.ParseInt(strings.TrimSuffix(sizeStr, "kb"), 10, 64)
		if err != nil || n <= 0 {
			return 0, fmt.Errorf("invalid max_body_size format")
		}
		if n > webhookBodyMaxBytes/bytesPerKB {
			return 0, fmt.Errorf("max_body_size exceeds maximum allowed size (10MB)")
		}
		limit = n * bytesPerKB
	case strings.HasSuffix(sizeStr, "mb"):
		n, err := strconv.ParseInt(strings.TrimSuffix(sizeStr, "mb"), 10, 64)
		if err != nil || n <= 0 {
			return 0, fmt.Errorf("invalid max_body_size format")
		}
		if n > webhookBodyMaxBytes/bytesPerMB {
			return 0, fmt.Errorf("max_body_size exceeds maximum allowed size (10MB)")
		}
		limit = n * bytesPerMB
	default:
		return 0, fmt.Errorf("invalid max_body_size format")
	}
	if limit > webhookBodyMaxBytes {
		return 0, fmt.Errorf("max_body_size exceeds maximum allowed size (10MB)")
	}
	return limit, nil
}

func validateIPWhitelist(c *gin.Context, cfg map[string]any) error {
	whitelist, _ := cfg["ip_whitelist"].([]any)
	if len(whitelist) == 0 {
		return nil
	}
	// Only trust the TCP peer. The public router does not restrict forwarded headers.
	clientIP := c.RemoteIP()
	for _, raw := range whitelist {
		rule, _ := raw.(string)
		if rule == "" {
			continue
		}
		if strings.Contains(rule, "/") {
			// CIDR
			_, ipNet, err := net.ParseCIDR(rule)
			if err != nil {
				continue
			}
			addr := net.ParseIP(clientIP)
			if addr != nil && ipNet.Contains(addr) {
				return nil
			}
			continue
		}
		// Exact match
		if clientIP == rule {
			return nil
		}
	}
	return fmt.Errorf("IP %s is not allowed by whitelist", clientIP)
}

func validateRateLimit(canvasID string, cfg map[string]any) error {
	rawRL, ok := cfg["rate_limit"].(map[string]any)
	if !ok || len(rawRL) == 0 {
		rawRL = map[string]any{"limit": 60, "per": "minute"}
	}
	limitF, ok := rawRL["limit"].(float64)
	if !ok {
		// JSON numbers often come back as float64; try int as well.
		if limitI, ok2 := rawRL["limit"].(int); ok2 {
			limitF = float64(limitI)
			ok = true
		}
	}
	if n, valid := rawRL["limit"].(json.Number); valid {
		limit, err := n.Int64()
		limitF, ok = float64(limit), err == nil
	}
	if !ok || limitF <= 0 {
		return fmt.Errorf("rate_limit.limit must be > 0")
	}
	per, _ := rawRL["per"].(string)
	if per == "" {
		per = "minute"
	}
	var window float64
	switch per {
	case "second":
		window = 1
	case "minute":
		window = 60
	case "hour":
		window = 3600
	case "day":
		window = 86400
	default:
		return fmt.Errorf("invalid rate_limit.per: %s", per)
	}

	key := fmt.Sprintf("rl:tb:%s", canvasID)
	ctx, cancel := context.WithTimeout(context.Background(), webhookRateLimitTimeout)
	defer cancel()

	rdb := rediscli.Get()
	if rdb == nil {
		return fmt.Errorf("rate limit error: redis not initialised")
	}
	allowed, err := rdb.EvalTokenBucketStrict(ctx, key, limitF, limitF/window)
	if err != nil {
		return fmt.Errorf("rate limit service unavailable")
	}
	if !allowed {
		return fmt.Errorf("too many requests (rate limit exceeded)")
	}
	return nil
}

func validateAuth(c *gin.Context, cfg map[string]any) error {
	authType, configured := cfg["auth_type"]
	if !configured || authType == "none" {
		allowed := false
		switch v := cfg["allow_anonymous"].(type) {
		case bool:
			allowed = v
		case int:
			allowed = v != 0
		case json.Number:
			n, err := v.Int64()
			allowed = err == nil && n != 0
		case string:
			switch strings.ToLower(strings.TrimSpace(v)) {
			case "1", "true", "yes", "on":
				allowed = true
			}
		}
		if !allowed {
			return errWebhookSecurityRequired
		}
		return nil
	}
	switch authType {
	case "token":
		return validateTokenAuth(c, cfg)
	case "basic":
		return validateBasicAuth(c, cfg)
	case "jwt":
		return validateJWTAuth(c, cfg)
	}
	return fmt.Errorf("unsupported auth_type")
}

func webhookAuthHeader(c *gin.Context, name string) string {
	// The outer API guard already consumes Authorization.
	if strings.EqualFold(name, "Authorization") {
		if value := c.GetHeader("X-Webhook-Authorization"); value != "" {
			return value
		}
	}
	return c.GetHeader(name)
}

func validateTokenAuth(c *gin.Context, cfg map[string]any) error {
	rawToken, _ := cfg["token"].(map[string]any)
	if rawToken == nil {
		return fmt.Errorf("Invalid token authentication")
	}
	header, _ := rawToken["token_header"].(string)
	want, _ := rawToken["token_value"].(string)
	if header == "" || want == "" {
		return fmt.Errorf("Invalid token authentication")
	}
	if subtle.ConstantTimeCompare([]byte(webhookAuthHeader(c, header)), []byte(want)) != 1 {
		return fmt.Errorf("Invalid token authentication")
	}
	return nil
}

func validateBasicAuth(c *gin.Context, cfg map[string]any) error {
	rawBasic, _ := cfg["basic_auth"].(map[string]any)
	if rawBasic == nil {
		return fmt.Errorf("Invalid Basic Auth credentials")
	}
	username, _ := rawBasic["username"].(string)
	password, _ := rawBasic["password"].(string)
	if username == "" || password == "" {
		return fmt.Errorf("Invalid Basic Auth credentials")
	}
	raw := webhookAuthHeader(c, "Authorization")
	scheme, value, ok := strings.Cut(raw, " ")
	data, err := base64.StdEncoding.DecodeString(value)
	u, p, found := strings.Cut(string(data), ":")
	if !ok || !strings.EqualFold(scheme, "Basic") || err != nil || !found || subtle.ConstantTimeCompare([]byte(u), []byte(username)) != 1 || subtle.ConstantTimeCompare([]byte(p), []byte(password)) != 1 {
		return fmt.Errorf("Invalid Basic Auth credentials")
	}
	return nil
}

func validateJWTAuth(c *gin.Context, cfg map[string]any) error {
	rawJWT, _ := cfg["jwt"].(map[string]any)
	if rawJWT == nil {
		return fmt.Errorf("jwt secret not configured")
	}
	secret, _ := rawJWT["secret"].(string)
	if secret == "" {
		return fmt.Errorf("jwt secret not configured")
	}

	authHeader := webhookAuthHeader(c, "Authorization")
	const prefix = "Bearer "
	if !strings.HasPrefix(authHeader, prefix) {
		return fmt.Errorf("missing bearer token")
	}
	tokenStr := strings.TrimSpace(authHeader[len(prefix):])
	if tokenStr == "" {
		return fmt.Errorf("empty bearer token")
	}

	alg, _ := rawJWT["algorithm"].(string)
	if alg == "" {
		alg = "HS256"
	}
	alg = strings.ToUpper(alg)

	// Build the parser options.
	parserOpts := []jwt.ParserOption{
		jwt.WithValidMethods([]string{alg}),
	}
	if aud, ok := rawJWT["audience"].(string); ok && aud != "" {
		parserOpts = append(parserOpts, jwt.WithAudience(aud))
	}
	if iss, ok := rawJWT["issuer"].(string); ok && iss != "" {
		parserOpts = append(parserOpts, jwt.WithIssuer(iss))
	}

	keyFunc, keyErr := jwtKeyFunc(alg, secret)
	if keyErr != nil {
		return keyErr
	}

	token, err := jwt.Parse(tokenStr, keyFunc, parserOpts...)
	if err != nil {
		return fmt.Errorf("invalid jwt: %s", err.Error())
	}
	if !token.Valid {
		return fmt.Errorf("invalid jwt")
	}

	claims, ok := token.Claims.(jwt.MapClaims)
	if !ok {
		return fmt.Errorf("invalid jwt claims")
	}

	required := collectStringSlice(rawJWT["required_claims"])
	reserved := splitCSV(jwtReservedClaims)
	for _, claim := range required {
		if contains(reserved, claim) {
			return fmt.Errorf("reserved jwt claim cannot be required: %s", claim)
		}
		if _, present := claims[claim]; !present {
			return fmt.Errorf("missing jwt claim: %s", claim)
		}
	}
	return nil
}

func jwtKeyFunc(alg, secret string) (jwt.Keyfunc, error) {
	switch alg {
	case "HS256", "HS384", "HS512":
		return func(_ *jwt.Token) (any, error) { return []byte(secret), nil }, nil
	case "RS256", "RS384", "RS512":
		pub, err := jwt.ParseRSAPublicKeyFromPEM([]byte(secret))
		if err != nil {
			return nil, fmt.Errorf("jwt rsa public key: %s", err.Error())
		}
		return func(_ *jwt.Token) (any, error) { return pub, nil }, nil
	case "ES256", "ES384", "ES512":
		pub, err := jwt.ParseECPublicKeyFromPEM([]byte(secret))
		if err != nil {
			return nil, fmt.Errorf("jwt ec public key: %s", err.Error())
		}
		return func(_ *jwt.Token) (any, error) { return pub, nil }, nil
	}
	return nil, fmt.Errorf("unsupported jwt algorithm: %s", alg)
}

func collectStringSlice(v any) []string {
	switch t := v.(type) {
	case string:
		s := strings.TrimSpace(t)
		if s == "" {
			return nil
		}
		return []string{s}
	case []string:
		out := make([]string, 0, len(t))
		for _, s := range t {
			s = strings.TrimSpace(s)
			if s != "" {
				out = append(out, s)
			}
		}
		return out
	case []any:
		out := make([]string, 0, len(t))
		for _, item := range t {
			if s, ok := item.(string); ok {
				s = strings.TrimSpace(s)
				if s != "" {
					out = append(out, s)
				}
			}
		}
		return out
	}
	return nil
}

func splitCSV(s string) []string {
	parts := strings.Split(s, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		if p != "" {
			out = append(out, p)
		}
	}
	return out
}
