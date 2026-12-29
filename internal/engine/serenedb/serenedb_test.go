package serenedb

import (
	"strings"
	"testing"

	"multirag/internal/server/config"
)

func TestConnectionConfiguration(t *testing.T) {
	t.Setenv("SERENEDB_DSN", "")
	dsn, err := buildDSN(config.SereneDBConfig{Host: "localhost", Password: "ab' cd", SSLMode: "require"})
	if err != nil || !strings.Contains(dsn, "password='ab\\' cd'") || !strings.Contains(dsn, "sslmode='require'") {
		t.Fatal("configuration not escaped")
	}
	t.Setenv("SERENEDB_DSN", "postgresql://admin:secret@private/tenant?sslmode=verify-full")
	dsn, err = buildDSN(config.SereneDBConfig{Host: "ignored"})
	if err != nil || strings.Contains(dsn, "ignored") || !strings.Contains(dsn, "sslmode=verify-full") || !strings.Contains(dsn, ":7890/tenant") {
		t.Fatal("complete URL must override all fields")
	}
	for _, bad := range []string{" ", "postgresql://admin:secret@/db", "postgresql://admin:secret@private/db?host=alternate", "postgresql://admin:secret@private"} {
		t.Setenv("SERENEDB_DSN", bad)
		if _, err := NewEngine(config.SereneDBConfig{}); err == nil || strings.Contains(err.Error(), "secret") {
			t.Fatal("malformed connection accepted or logged")
		}
	}
}

func TestFieldDecoding(t *testing.T) {
	if validIdentifier("bad.column") || validIdentifier("name;") || validIdentifier(strings.Repeat("n", 64)) || !validIdentifier("multirag_tenant_01") {
		t.Fatal("identifier validation")
	}
	if _, err := decodeValue("chunk_data", "{"); err == nil {
		t.Fatal("invalid JSON accepted")
	}
	if _, err := decodeValue("q_4_vec", "{1,x}"); err == nil {
		t.Fatal("invalid vector accepted")
	}
	if _, err := decodeValue("important_kwd", "{}"); err != nil {
		t.Fatal(err)
	}
}
