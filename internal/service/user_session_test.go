package service

import (
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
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
		current, code, err := service.startSession(&user)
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
	if _, err := service.Logout(&stale); err != nil {
		t.Fatal(err)
	}
	current, _ := read()
	if first == second || utility.MatchesUserSession(first, &current) || !utility.MatchesUserSession(second, &current) {
		t.Fatal("old session survived login")
	}
	if _, err := service.ChangePassword(&user, &ChangePasswordRequest{NewPassword: &next}); err == nil {
		t.Fatal("missing current password accepted")
	}
	if tok, h := read(); tok != current || h != hash {
		t.Fatal("failed change mutated account")
	}
	if _, err := service.ChangePassword(&user, &ChangePasswordRequest{Password: &old, NewPassword: &next}); err != nil {
		t.Fatal(err)
	}
	revoked, stored := read()
	if !strings.HasPrefix(revoked, "INVALID_") || !common.VerifyPassword(next, stored) {
		t.Fatal("password and session were not updated together")
	}
	if _, _, err := service.startSession(&user); err == nil {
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
