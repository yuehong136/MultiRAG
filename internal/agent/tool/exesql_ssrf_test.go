package tool

import (
	"context"
	"database/sql"
	"errors"
	"net"
	"strings"
	"testing"

	"multirag/internal/utility"
)

func TestExeSQLValidatesHostBeforeDial(t *testing.T) {
	t.Setenv("MULTIRAG_ENV", "development")
	t.Setenv("ALLOW_ANY_HOST", "true")
	for _, host := range []string{"localhost.", "127.0.0.1", "169.254.169.254", "168.63.129.16", "100.64.0.1", "::ffff:127.0.0.1", "2002:7f00:1::", "64:ff9b::7f00:1", "::1", "10.0.0.4", "host:80", "host/extra", "host@domain", "host\t.invalid"} {
		cfg := testConn()
		cfg.Host = host
		tool := NewExeSQLTool(cfg)
		tool.dialer = func(string, string) (*sql.DB, error) { t.Fatal("unexpected database open"); return nil, nil }
		if _, err := tool.InvokableRun(t.Context(), `{"sql":"SELECT 1"}`); !errors.Is(err, ErrSSRFBlocked) {
			t.Errorf("host=%q err=%v", host, err)
		}
	}
	for _, host := range []string{"127.0.0.1", "168.63.129.16", "64:ff9b::7f00:1", "::1"} {
		target := "https://" + net.JoinHostPort(host, "443")
		if _, _, err := ResolveAndValidate(target); !errors.Is(err, ErrSSRFBlocked) {
			t.Errorf("tool accepted %q: %v", host, err)
		}
		if _, _, err := utility.AssertURLSafe(t.Context(), target); err == nil {
			t.Errorf("MCP accepted %q", host)
		}
	}
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := ValidateDBHost(cancelled, "1.1.1.1"); !errors.Is(err, context.Canceled) {
		t.Fatalf("lost cancellation: %v", err)
	}
}

func TestExeSQLUsesSingleNumericPin(t *testing.T) {
	for _, dbType := range []string{"mysql", "postgresql", "mssql", "trino"} {
		cfg := testConn()
		cfg.DBType = dbType
		cfg.Host = "2606:4700:4700::1111"
		tool := NewExeSQLTool(cfg)
		stopped := errors.New("inspected DSN")
		tool.dialer = func(driver, dsn string) (*sql.DB, error) {
			if !strings.Contains(dsn, "[2606:4700:4700::1111]:3306") {
				t.Errorf("incorrect IPv6 host in %s", driver)
			}
			return nil, stopped
		}
		if _, err := tool.InvokableRun(t.Context(), `{"sql":"SELECT 1"}`); !errors.Is(err, stopped) {
			t.Errorf("%s: %v", dbType, err)
		}
	}
	lookup := func(context.Context, string, string) ([]net.IP, error) {
		return []net.IP{net.ParseIP("1.1.1.1"), net.ParseIP("10.0.0.1")}, nil
	}
	if _, ip, err := resolvePublicHost(t.Context(), "db.example", lookup); !errors.Is(err, ErrSSRFBlocked) || ip != nil {
		t.Fatal("accepted a mixed public and private answer")
	}
}
