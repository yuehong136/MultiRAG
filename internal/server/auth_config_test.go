package server

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	serverconfig "multirag/internal/server/config"
)

type lostSecretStore struct{}

func (lostSecretStore) Get(context.Context, string) (string, error)             { return "", nil }
func (lostSecretStore) Set(context.Context, string, string, time.Duration) bool { return false }
func (lostSecretStore) SetNX(context.Context, string, string, time.Duration) (bool, error) {
	return false, nil
}

type failedSecretStore struct{ lostSecretStore }

func (failedSecretStore) Get(context.Context, string) (string, error) {
	return "", errors.New("unavailable")
}

func TestAuthConfigurationAndSecretFailure(t *testing.T) {
	preserveConfig(t)
	previousVariables := globalVariables
	t.Cleanup(func() { globalVariables = previousVariables })
	config := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(config, []byte("multirag:\n  secret_key: 'owned-test-key-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'\nauthentication:\n  enable_register: false\n  disable_password_login: true\n"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("DISABLE_PASSWORD_LOGIN", "false")
	if err := Init(config); err != nil {
		t.Fatal(err)
	}
	if GetConfig().EnableRegister() || GetConfig().Authentication().DisablePasswordLogin {
		t.Fatal("auth switch precedence")
	}
	globalVariables = nil
	if err := InitVariables(t.Context(), nil); err != nil {
		t.Fatal("fixed key must not use Redis", err)
	}
	if GetSecretKey() != GetConfig().Server().SecretKey {
		t.Fatal("configured key not used")
	}
	globalVariables = nil
	if err := Init(config, func(v *serverconfig.Settings) { v.Server.SecretKey = "" }); err != nil {
		t.Fatal(err)
	}
	if err := InitVariables(t.Context(), failedSecretStore{}); err == nil {
		t.Fatal("Redis failure accepted")
	}
	if GetSecretKey() != "" {
		t.Fatal("uninitialized fallback key")
	}
	if _, err := GetOrCreateKey(t.Context(), lostSecretStore{}, "owned", "candidate"); err == nil {
		t.Fatal("unpersisted losing candidate accepted")
	}
	if _, err := GetOrCreateKey(t.Context(), lostSecretStore{}, "owned", ""); err == nil {
		t.Fatal("empty candidate accepted")
	}
	t.Setenv("REGISTER_ENABLED", "invalid")
	if err := Init(config); err == nil {
		t.Fatal("malformed authentication flag accepted")
	}
}
