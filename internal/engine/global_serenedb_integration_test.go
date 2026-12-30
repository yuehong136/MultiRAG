//go:build integration

package engine

import (
	"os"
	"testing"

	serverconfig "multirag/internal/server/config"
	"multirag/internal/tokenizer"
)

func TestSereneDBFactory(t *testing.T) {
	dsn := os.Getenv("SERENEDB_TEST_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("requires dedicated SERENEDB_TEST_DSN")
		}
		t.Skip("requires dedicated SERENEDB_TEST_DSN")
	}
	if Get() != nil {
		t.Fatal("expected isolated engine")
	}
	before := tokenizer.EngineType()
	t.Cleanup(func() {
		if err := Close(); err != nil {
			t.Error(err)
		}
		tokenizer.SetEngineType(before)
	})
	cfg := serverconfig.DocEngineConfig{Type: serverconfig.EngineSereneDB, SereneDB: &serverconfig.SereneDBConfig{}}
	t.Setenv("SERENEDB_DSN", dsn)
	if err := InitWithConfig(cfg); err != nil {
		t.Fatal(err)
	}
	active := Get()
	if active == nil || GetEngineType() != EngineSereneDB || Type(active) != EngineSereneDB || tokenizer.EngineType() != "serenedb" || !SupportsPageRank(active) {
		t.Fatal("SereneDB capabilities not registered")
	}
	if err := InitWithConfig(cfg); err != nil || active != Get() {
		t.Fatal("unexpected replacement", err)
	}
	if err := Close(); err != nil || Get() != nil || GetEngineType() != "" || tokenizer.EngineType() != "" {
		t.Fatal("incomplete shutdown", err)
	}
}
