package config

import (
	"strings"
	"testing"
)

func TestSereneDBExplicitSelection(t *testing.T) {
	for _, key := range []string{"DOC_ENGINE", "SERENEDB_DSN", "SERENEDB_PORT", "SERENEDB_HOST", "SERENEDB_DBNAME", "SERENEDB_USER", "SERENEDB_SSLMODE", "SERENEDB_PASSWORD", "DB_TYPE", "STORAGE_IMPL"} {
		t.Setenv(key, "")
	}
	base := "postgresql: {host: main, port: 5432, dbname: business, user: app}\nredis: {host: 'cache:6379'}\nminio: {host: 'files:9000'}\n"
	path := input(t, base+"serenedb: {host: search, port: 8123, db_name: searchdb, user: catalog, sslmode: require}\n")
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DocEngine().Type != EngineMilvus || cfg.DocEngine().SereneDB != nil {
		t.Fatal("a section must not select a document store")
	}
	t.Setenv("DOC_ENGINE", "SereneDB")
	cfg, err = Load(input(t, base))
	if err != nil {
		t.Fatal(err)
	}
	defaults := SereneDBConfig{Host: "serenedb", Port: 7890, DBName: "postgres", User: "postgres", SSLMode: "disable"}
	if cfg.DocEngine().Type != EngineSereneDB || *cfg.DocEngine().SereneDB != defaults {
		t.Fatal("wrong document defaults")
	}

	t.Setenv("SERENEDB_PORT", "8301")
	t.Setenv("SERENEDB_PASSWORD", "p ' \\ w")
	cfg, err = Load(path)
	if err != nil {
		t.Fatal(err)
	}
	got := cfg.DocEngine().SereneDB
	if got.Host != "search" || got.User != "catalog" || got.Password != "p ' \\ w" || got.DBName != "searchdb" || got.Port != 8301 || got.SSLMode != "require" || cfg.Database().Database != "business" {
		t.Fatal("section and environment settings crossed stores")
	}
	got.Host = "foreign"
	if cfg.DocEngine().SereneDB.Host != "search" {
		t.Fatal("mutable SereneDB snapshot")
	}

	for _, val := range []string{"0", "-1", "65536", "private-port"} {
		t.Setenv("SERENEDB_PORT", val)
		if _, err := Load(path); err == nil || strings.Contains(err.Error(), "private-") {
			t.Fatal("invalid port accepted or leaked")
		}
	}
	t.Setenv("SERENEDB_DSN", "postgresql://example.invalid/search")
	cfg, err = Load(path)
	if err != nil || *cfg.DocEngine().SereneDB != (SereneDBConfig{}) {
		t.Fatal("DSN must not inherit other fields")
	}
	t.Setenv("SERENEDB_DSN", "")
	t.Setenv("SERENEDB_PORT", "")
	t.Setenv("SERENEDB_SSLMODE", "private-mode")
	if _, err := Load(path); err == nil || strings.Contains(err.Error(), "private-mode") {
		t.Fatal("invalid sslmode accepted or leaked")
	}
}
