package entity

import "testing"

func TestUserCanSignInOnlyWhenValidActiveAndAuthenticated(t *testing.T) {
	valid := "1"
	invalid := "0"
	ok := User{Status: &valid, IsActive: true, IsAuthenticated: true}
	if !ok.CanSignIn() {
		t.Fatal("a valid, active, authenticated user must be able to sign in")
	}
	for name, user := range map[string]*User{
		"no user":         nil,
		"no status":       {IsActive: true, IsAuthenticated: true},
		"invalid status":  {Status: &invalid, IsActive: true, IsAuthenticated: true},
		"inactive":        {Status: &valid, IsAuthenticated: true},
		"unauthenticated": {Status: &valid, IsActive: true},
		"anonymous":       {Status: &valid, IsActive: true, IsAuthenticated: true, IsAnonymous: true},
	} {
		if user.CanSignIn() {
			t.Errorf("%s: CanSignIn = true", name)
		}
	}
}

func TestUserSignedOutByInvalidatedAccessToken(t *testing.T) {
	live := "a1b2c3d4"
	ended := "INVALID_a1b2c3d4"
	for name, tc := range map[string]struct {
		user *User
		want bool
	}{
		"no user":         {nil, false},
		"no access token": {&User{}, false},
		"live token":      {&User{AccessToken: &live}, false},
		"after logout":    {&User{AccessToken: &ended}, true},
	} {
		if got := tc.user.SignedOut(); got != tc.want {
			t.Errorf("%s: SignedOut = %v, want %v", name, got, tc.want)
		}
	}
}
