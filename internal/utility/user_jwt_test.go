package utility

import (
	"github.com/golang-jwt/jwt/v4"
	"testing"
	"time"
)

func TestMainAPIJWTRequiresHS256SubjectAndExpiry(t *testing.T) {
	key := "owned-test-key-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
	token, err := SignUserJWT("a1b2c3d4e5f60718293a4b5c6d7e8f90", key)
	if err != nil {
		t.Fatal(err)
	}
	if claims, err := ParseUserJWT("Bearer "+token, key); err != nil || claims.Subject != "a1b2c3d4e5f60718293a4b5c6d7e8f90" {
		t.Fatal("JWT roundtrip", err)
	}
	for _, claims := range []jwt.RegisteredClaims{
		{Subject: "a1b2c3d4e5f60718293a4b5c6d7e8f90"},
		{Subject: "a1b2c3d4e5f60718293a4b5c6d7e8f90", ExpiresAt: jwt.NewNumericDate(time.Now().Add(-time.Minute))},
		{ExpiresAt: jwt.NewNumericDate(time.Now().Add(time.Minute))},
	} {
		for _, algorithm := range []*jwt.SigningMethodHMAC{jwt.SigningMethodHS256, jwt.SigningMethodHS384} {
			invalid, _ := jwt.NewWithClaims(algorithm, claims).SignedString([]byte(key))
			if _, err := ParseUserJWT(invalid, key); err == nil {
				t.Fatal("invalid JWT accepted")
			}
		}
	}
	if _, err := ParseUserJWT(token, key+"wrong"); err == nil {
		t.Fatal("wrong key accepted")
	}
	if _, err := SignUserJWT("a1b2c3d4e5f60718293a4b5c6d7e8f90", ""); err == nil {
		t.Fatal("missing key accepted")
	}
}

func TestUserSessionBinding(t *testing.T) {
	const key = "test-session-key-for-interoperability"
	first, second := NewSessionToken(), NewSessionToken()
	invalid, legacy := "INVALID_"+GenerateToken(), GenerateToken()
	raw, err := SignUserJWT("u", key, &first)
	if err != nil {
		t.Fatal(err)
	}
	claims, err := ParseUserJWT(raw, key)
	if err != nil || claims.Subject != "u" || len(claims.ID) != 64 || !MatchesUserSession(claims.ID, &first) {
		t.Fatal("current session rejected", err)
	}
	for _, stored := range []*string{&second, &invalid, &legacy, nil} {
		if MatchesUserSession(claims.ID, stored) {
			t.Fatal("rotated session accepted")
		}
	}
	if MatchesUserSession("", &first) || MatchesUserSession("", &invalid) || !MatchesUserSession("", &legacy) {
		t.Fatal("unbound JWT must only match a legacy session")
	}
	if _, err := SignUserJWT("u", key, &invalid); err == nil {
		t.Fatal("signed an invalidated session")
	}
}

func TestUserSessionMalformedClaimsAreNotLegacy(t *testing.T) {
	const key = "test-session-key"
	for _, value := range []any{nil, "", 123, "short"} {
		signed, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.MapClaims{"sub": "u", "exp": time.Now().Add(time.Hour).Unix(), "jti": value}).SignedString([]byte(key))
		if err != nil {
			t.Fatal(err)
		}
		if _, err := ParseUserJWT(signed, key); err == nil {
			t.Fatal("malformed jti treated as a legacy login")
		}
	}
}
