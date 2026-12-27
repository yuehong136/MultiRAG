package service

import (
	"context"
	"errors"
	"strings"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/server"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
	"os"
	"path/filepath"
)

func TestUserSessionRotationAndPasswordChange(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := f.DB.AutoMigrate(&entity.User{}); err != nil {
		t.Fatal(err)
	}
	old, next := "old password", "changed password"
	hash, err := common.HashPassword(old)
	if err != nil {
		t.Fatal(err)
	}
	active := "1"
	user := entity.User{ID: utility.GenerateToken(), Email: f.Prefix + "@example.test", Nickname: "session", Password: &hash, Status: &active}
	if err := f.DB.Create(&user).Error; err != nil {
		t.Fatal(err)
	}
	service := NewUserService()
	read := func() (string, string) {
		t.Helper()
		var current, stored string
		if err := f.Read.QueryRowContext(t.Context(), "SELECT access_token,password FROM t_ai_users WHERE id=$1", user.ID).Scan(&current, &stored); err != nil {
			t.Fatal(err)
		}
		return current, stored
	}
	login := func() string {
		t.Helper()
		current, code, err := service.startSession(t.Context(), &user)
		if err != nil || code != common.CodeSuccess {
			t.Fatal("login", err)
		}
		signed, err := utility.SignUserJWT(current.ID, "test secret", current.AccessToken)
		if err != nil {
			t.Fatal(err)
		}
		claims, err := utility.ParseUserJWT(signed, "test secret")
		tok, _ := read()
		if err != nil || !utility.MatchesUserSession(claims.ID, &tok) || claims.ID == "" {
			t.Fatal("new session not persisted")
		}
		return claims.ID
	}
	first := login()
	stale := user
	second := login()
	if _, err := service.Logout(t.Context(), &stale); err != nil {
		t.Fatal(err)
	}
	current, _ := read()
	if first == second || utility.MatchesUserSession(first, &current) || !utility.MatchesUserSession(second, &current) {
		t.Fatal("old session survived login")
	}
	if _, err := service.ChangePassword(t.Context(), &user, &ChangePasswordRequest{NewPassword: &next}); err == nil {
		t.Fatal("missing current password accepted")
	}
	if tok, h := read(); tok != current || h != hash {
		t.Fatal("failed change mutated account")
	}
	if _, err := service.ChangePassword(t.Context(), &user, &ChangePasswordRequest{Password: &old, NewPassword: &next}); err != nil {
		t.Fatal(err)
	}
	revoked, stored := read()
	if !strings.HasPrefix(revoked, "INVALID_") || !common.VerifyPassword(next, stored) {
		t.Fatal("password and session were not updated together")
	}
	if _, _, err := service.startSession(t.Context(), &user); err == nil {
		t.Fatal("stale credential check overwrote password reset")
	}
	if tok, h := read(); tok != revoked || h != stored {
		t.Fatal("stale login mutated account")
	}
	user.Password = &stored
	login()
	tok, _ := read()
	if utility.MatchesUserSession(second, &tok) || utility.MatchesUserSession("", &tok) {
		t.Fatal("login restored an old JWT")
	}
}

func TestLogoutOnlyRevokesMatchingSession(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := f.DB.AutoMigrate(&entity.User{}); err != nil {
		t.Fatal(err)
	}
	current := utility.NewSessionToken()
	other := current
	rows := []entity.User{
		{ID: "first", Email: "first@example.invalid", Nickname: "first", AccessToken: &current},
		{ID: "second", Email: "second@example.invalid", Nickname: "second", AccessToken: &other},
		{ID: "legacy", Email: "legacy@example.invalid", Nickname: "legacy"},
	}
	if err := f.DB.Create(&rows).Error; err != nil {
		t.Fatal(err)
	}
	var affected int64
	if err := f.DB.Callback().Update().After("gorm:update").Register("test:logout_rows", func(tx *gorm.DB) { affected = tx.RowsAffected }); err != nil {
		t.Fatal(err)
	}
	logout := func(user *entity.User, want int64) {
		t.Helper()
		affected = -1
		if code, err := NewUserService().Logout(t.Context(), user); err != nil || code != common.CodeSuccess {
			t.Fatal("logout failed", err)
		}
		t.Logf("logout %s affected %d row(s)", user.ID, affected)
		if affected != want {
			t.Fatalf("logout affected %d row(s), want %d", affected, want)
		}
	}
	read := func(id string) string {
		t.Helper()
		var marker string
		if err := f.Read.QueryRowContext(t.Context(), "SELECT access_token FROM t_ai_users WHERE id=$1", id).Scan(&marker); err != nil {
			t.Fatal(err)
		}
		return marker
	}
	stale := utility.NewSessionToken()
	logout(&entity.User{ID: "first", AccessToken: &stale}, 0)
	if read("first") != other {
		t.Fatal("stale logout revoked a new login")
	}
	logout(&rows[0], 1)
	if !strings.HasPrefix(read("first"), "INVALID_") || read("second") != other {
		t.Fatal("current logout affected the wrong account")
	}
	logout(&entity.User{ID: "first", AccessToken: &other}, 0)
	logout(&rows[2], 1)
	if !strings.HasPrefix(read("legacy"), "INVALID_") {
		t.Fatal("legacy session still active")
	}
}

func TestCanceledUserRequestDoesNotRotateSession(t *testing.T) {
	f := scratch.New(t)
	oldDB := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = oldDB })
	if err := f.DB.AutoMigrate(&entity.User{}); err != nil {
		t.Fatal(err)
	}
	active, secret, token := "1", "password hash", "unchanged"
	user := entity.User{ID: f.Prefix + "session", Email: f.Prefix + "@example.test", Nickname: "owner", Password: &secret, AccessToken: &token, Status: &active}
	if err := f.DB.Create(&user).Error; err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	svc := NewUserService()
	if _, _, err := svc.GetUserByID(ctx, 42); !errors.Is(err, context.Canceled) {
		t.Fatalf("lookup lost cancellation: %v", err)
	}
	if _, _, err := svc.startSession(ctx, &user); !errors.Is(err, context.Canceled) {
		t.Fatalf("write lost cancellation: %v", err)
	}
	var current string
	if err := f.Read.QueryRowContext(t.Context(), "SELECT access_token FROM t_ai_users WHERE id=$1", user.ID).Scan(&current); err != nil || current != "unchanged" || user.AccessToken == nil || *user.AccessToken != "unchanged" {
		t.Fatalf("session changed after cancellation: %v", err)
	}
}

func TestEmailLoginLookupErrors(t *testing.T) {
	f := scratch.New(t)
	oldDB := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = oldDB })
	if server.GetConfig() == nil {
		path := filepath.Join(t.TempDir(), "config.yaml")
		if err := os.WriteFile(path, []byte("{}"), 0600); err != nil {
			t.Fatal(err)
		}
		if err := server.FromConfigFile(path); err != nil {
			t.Fatal(err)
		}
	}
	svc := NewUserService()
	req := &EmailLoginRequest{Email: f.Prefix + "@example.invalid"}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, code, err := svc.LoginAdmin(ctx, req); code != common.CodeServerError || !errors.Is(err, context.Canceled) {
		t.Fatalf("admin lookup lost cancellation: %v", err)
	}
	if _, code, err := svc.LoginByEmail(ctx, req); code != common.CodeServerError || !errors.Is(err, context.Canceled) {
		t.Fatalf("lookup lost cancellation: %v", err)
	}
	if _, code, err := svc.LoginByEmail(t.Context(), req); code != common.CodeServerError || err == nil || errors.Is(err, gorm.ErrRecordNotFound) {
		t.Fatal("missing table became an authentication error")
	}
	if err := f.DB.AutoMigrate(&entity.User{}); err != nil {
		t.Fatal(err)
	}
	if _, code, err := svc.LoginByEmail(t.Context(), req); code != common.CodeAuthenticationError || err == nil {
		t.Fatal("missing user must remain an authentication error")
	}
}
