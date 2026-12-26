package server

import (
	"os"
	"path/filepath"
	"testing"
)

func TestOptionalServicesInventory(t *testing.T) {
	oldCfg, oldViper, oldRows := globalConfig, globalViper, allConfigs
	t.Cleanup(func() { globalConfig, globalViper, allConfigs = oldCfg, oldViper, oldRows })
	path := filepath.Join(t.TempDir(), "config.yaml")
	load := func(enabled string) map[string]map[string]any {
		t.Helper()
		config := "otel: {enabled: " + enabled + ", host: trace, port: 14318, sample_ratio: 0.7}\n" +
			"clickhouse: {enabled: " + enabled + ", host: analytics, port: 19000, user: reader, password: private-value, database: reporting, secure: true}\n"
		if err := os.WriteFile(path, []byte(config), 0600); err != nil {
			t.Fatal(err)
		}
		if err := Init(path); err != nil {
			t.Fatal(err)
		}
		rows := make(map[string]map[string]any)
		for _, item := range GetAllConfigs() {
			kind, _ := item["service_type"].(string)
			if kind != "olap" && kind != "tracing" {
				continue
			}
			if rows[kind] != nil || len(item) != 5 {
				t.Fatalf("duplicate service or private fields: %s", kind)
			}
			rows[kind] = item
		}
		return rows
	}
	if len(load("false")) != 0 {
		t.Fatal("disabled probes in service list")
	}
	for range 2 {
		rows := load("true")
		if rows["tracing"]["port"] != 14318 || rows["tracing"]["host"] != "trace" || rows["olap"]["port"] != 19000 || rows["olap"]["host"] != "analytics" {
			t.Fatal("incorrect inventory")
		}
		if cfg := GetConfig().ClickHouse; !cfg.Enabled || !cfg.Secure || cfg.User != "reader" || cfg.Database != "reporting" || cfg.Password != "private-value" {
			t.Fatal("native connection config lost")
		}
	}
	if len(load("false")) != 0 {
		t.Fatal("stale probes after config reload")
	}
}

func TestOptionalServiceHostValidation(t *testing.T) {
	for _, host := range []string{"localhost", "clickhouse_1", "analytics.internal", "127.0.0.1", "::1"} {
		if !validServiceHost(host) {
			t.Errorf("rejected %q", host)
		}
	}
	for _, host := range []string{"", "-", "bad host", "http://user:private@server", "alpha:9999", "host/path", "bad?arg=value", "host@other"} {
		if validServiceHost(host) {
			t.Error("accepted malformed service host")
		}
	}
	oldCfg, oldViper, oldRows := globalConfig, globalViper, allConfigs
	t.Cleanup(func() { globalConfig, globalViper, allConfigs = oldCfg, oldViper, oldRows })
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte("clickhouse: {enabled: true, host: 'tcp://user:private@host:9000'}\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := Init(path); err != nil {
		t.Fatal(err)
	}
	for _, row := range GetAllConfigs() {
		if row["service_type"] == "olap" {
			if row["host"] != "-" || row["port"] != "-" {
				t.Fatal("leaked malformed OLAP address")
			}
			return
		}
	}
	t.Fatal("no service row for enabled analytics")
}
