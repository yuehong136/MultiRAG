package skills

import (
	"context"
	"errors"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/utility"
)

const authTestSecret = "owned-skills-signing-key-32-bytes-minimum"

func authService(t *testing.T) (*Service, sqlmock.Sqlmock) {
	t.Helper()
	db, mock, err := sqlmock.New()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	handle, err := gorm.Open(postgres.New(postgres.Config{Conn: db}), &gorm.Config{DisableAutomaticPing: true, Logger: logger.Discard})
	if err != nil {
		t.Fatal(err)
	}
	// Stop after the user credentials: an API-token fallback is not under test.
	t.Setenv("DISABLE_SDK", "1")
	return &Service{DB: handle}, mock
}

type authUser struct {
	status        string
	active        bool
	authenticated bool
	anonymous     bool
	accessToken   any
}

func (u authUser) rows(id string) *sqlmock.Rows {
	return sqlmock.NewRows([]string{"id", "status", "is_active", "is_authenticated", "is_anonymous", "access_token"}).
		AddRow(id, u.status, u.active, u.authenticated, u.anonymous, u.accessToken)
}

// A made-up access token, long enough for Authenticate (32+ characters) and
// plainly not a secret, so secret scanners leave it alone.
const fakeAccessToken = "fake-access-token-00000000000000000000"

var validAuthUser = authUser{status: "1", active: true, authenticated: true, accessToken: fakeAccessToken}

func refusals() map[string]authUser {
	disabled, inactive, unauthenticated, anonymous, signedOut := validAuthUser, validAuthUser, validAuthUser, validAuthUser, validAuthUser
	disabled.status = "0"
	inactive.active = false
	unauthenticated.authenticated = false
	anonymous.anonymous = true
	signedOut.accessToken = "INVALID_" + fakeAccessToken
	return map[string]authUser{"disabled": disabled, "inactive": inactive, "unauthenticated": unauthenticated, "anonymous": anonymous, "signed out": signedOut}
}

func assertUnauthorized(t *testing.T, got string, err error) {
	t.Helper()
	var problem *Error
	if got != "" || !errors.As(err, &problem) || problem.Status != 401 {
		t.Fatalf("Authenticate = %q, %v; want 401", got, err)
	}
}

func TestSessionTokensNameUsersWhoCanStillSignIn(t *testing.T) {
	const userID = "0123456789abcdef0123456789abcdef"
	session, err := utility.SignUserJWT(userID, authTestSecret)
	if err != nil {
		t.Fatal(err)
	}

	service, mock := authService(t)
	mock.ExpectQuery(`FROM "t_ai_users" WHERE id = \$1`).WithArgs(userID, 1).WillReturnRows(validAuthUser.rows(userID))
	if got, err := service.Authenticate(context.Background(), "Bearer "+session, authTestSecret); err != nil || got != userID {
		t.Fatalf("valid user: Authenticate = %q, %v", got, err)
	}

	for name, user := range refusals() {
		t.Run(name, func(t *testing.T) {
			service, mock := authService(t)
			mock.ExpectQuery(`FROM "t_ai_users" WHERE id = \$1`).WithArgs(userID, 1).WillReturnRows(user.rows(userID))
			got, err := service.Authenticate(context.Background(), "Bearer "+session, authTestSecret)
			assertUnauthorized(t, got, err)
			if err := mock.ExpectationsWereMet(); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestAccessTokensNameUsersWhoCanStillSignIn(t *testing.T) {
	const userID = "fedcba9876543210fedcba9876543210"
	const access = fakeAccessToken
	signed, err := utility.DumpAccessToken(access, authTestSecret)
	if err != nil {
		t.Fatal(err)
	}

	service, mock := authService(t)
	mock.ExpectQuery(`FROM "t_ai_users" WHERE access_token = \$1`).WithArgs(access, 1).WillReturnRows(validAuthUser.rows(userID))
	if got, err := service.Authenticate(context.Background(), signed, authTestSecret); err != nil || got != userID {
		t.Fatalf("valid user: Authenticate = %q, %v", got, err)
	}

	for _, name := range []string{"disabled", "inactive", "unauthenticated", "anonymous"} {
		user := refusals()[name]
		t.Run(name, func(t *testing.T) {
			service, mock := authService(t)
			mock.ExpectQuery(`FROM "t_ai_users" WHERE access_token = \$1`).WithArgs(access, 1).WillReturnRows(user.rows(userID))
			got, err := service.Authenticate(context.Background(), signed, authTestSecret)
			assertUnauthorized(t, got, err)
			if err := mock.ExpectationsWereMet(); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestSessionRotationRejectsOldAndUnboundJWT(t *testing.T) {
	const userID = "abc123"
	current := utility.NewSessionToken()
	old := utility.NewSessionToken()
	user := validAuthUser
	user.accessToken = current
	service, mock := authService(t)
	for _, session := range []*string{&current, &old, nil} {
		var signed string
		var err error
		if session == nil {
			signed, err = utility.SignUserJWT(userID, authTestSecret)
		} else {
			signed, err = utility.SignUserJWT(userID, authTestSecret, session)
		}
		if err != nil {
			t.Fatal(err)
		}
		mock.ExpectQuery(`FROM "t_ai_users" WHERE id = \$1`).WithArgs(userID, 1).WillReturnRows(user.rows(userID))
		got, err := service.Authenticate(t.Context(), "Bearer "+signed, authTestSecret)
		if session == &current {
			if err != nil || got != userID {
				t.Fatal("current session rejected", err)
			}
		} else {
			assertUnauthorized(t, got, err)
		}
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}
