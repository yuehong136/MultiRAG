package server

import (
	"os"
	"path/filepath"
	"testing"
	"time"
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

func TestIngestorUsesOwnQueueAndRedisRemainsCache(t *testing.T) {
	oldCfg, oldViper, oldRows := globalConfig, globalViper, allConfigs
	t.Cleanup(func() { globalConfig, globalViper, allConfigs = oldCfg, oldViper, oldRows })
	path := filepath.Join(t.TempDir(), "config.yaml")
	load := func(extra string) error {
		t.Helper()
		input := "task_executor: {message_queue_type: redis}\nredis: {host: '127.0.0.1:6380', db: 3}\nnats: {host: localhost, port: 4223}\n" + extra
		if err := os.WriteFile(path, []byte(input), 0600); err != nil {
			t.Fatal(err)
		}
		return Init(path)
	}
	if err := load("ingestor: {mq_type: nats}\n"); err != nil {
		t.Fatal(err)
	}
	if GetConfig().Ingestor.MQType != "nats" {
		t.Fatal("Python worker configuration overrode ingestor")
	}
	inventory := map[string]map[string]any{}
	for _, item := range GetAllConfigs() {
		inventory[item["name"].(string)] = item
	}
	cache := inventory["redis"]
	if cache["service_type"] != "cache" || cache["extra"].(map[string]any)["mq_type"] != nil || cache["extra"].(map[string]any)["database"] != 3 {
		t.Fatal("invalid cache inventory")
	}
	if inventory["nats"]["service_type"] != "message_queue" || inventory["nats"]["port"] != 4223 || inventory["task_executor"] != nil {
		t.Fatal("incorrect queue inventory")
	}
	if row := inventory["ingestor"]; row["service_type"] != "ingestor" || row["extra"].(map[string]any)["mq_type"] != "nats" {
		t.Fatal("no ingestor configuration")
	}
	if err := load(""); err != nil || GetConfig().Ingestor.MQType != "" {
		t.Fatalf("retained a stale queue on reload: %v", err)
	}
	for _, item := range GetAllConfigs() {
		if item["name"] == "ingestor" {
			t.Fatal("invented an unconfigured ingestor")
		}
	}
	if err := load("ingestor: {mq_type: redis}\n"); err == nil {
		t.Fatal("unsupported Go queue accepted")
	}
	t.Setenv("MULTIRAG_INGESTOR_MQ_TYPE", "nats")
	if err := load(""); err != nil || GetConfig().Ingestor.MQType != "nats" {
		t.Fatalf("environment override lost: %v", err)
	}
}

func TestGeneralHeartbeatSeconds(t *testing.T) {
	oldCfg, oldViper := globalConfig, globalViper
	t.Cleanup(func() { globalConfig, globalViper = oldCfg, oldViper })
	t.Setenv("MULTIRAG_GENERAL_HEARTBEAT_INTERVAL", "")
	path := filepath.Join(t.TempDir(), "heartbeat.yaml")
	for _, tc := range []struct {
		value string
		want  time.Duration
	}{
		{"", 3 * time.Second},
		{"1", time.Second},
		{"179", 179 * time.Second},
		{"9223372036", 9223372036 * time.Second},
		{"9223372037", 0},
		{"18446744073709551616", 0},
		{"-1", 0}, {"0", 0}, {"1.75", 0}, {"3ns", 0}, {"true", 0},
	} {
		body := "{}"
		if tc.value != "" {
			body = "general:\n  heartbeat_interval: " + tc.value + "\n"
		}
		if err := os.WriteFile(path, []byte(body), 0600); err != nil {
			t.Fatal(err)
		}
		err := FromConfigFile(path)
		if tc.want == 0 {
			if err == nil {
				t.Fatalf("accepted invalid heartbeat interval %q", tc.value)
			}
		} else if err != nil || globalConfig.General.HeartbeatInterval != tc.want {
			t.Fatalf("heartbeat interval %q: expected %v, err=%v", tc.value, tc.want, err)
		}
	}
	t.Setenv("MULTIRAG_GENERAL_HEARTBEAT_INTERVAL", "7")
	if err := FromConfigFile(path); err != nil || globalConfig.General.HeartbeatInterval != 7*time.Second {
		t.Fatalf("environment override: %v", err)
	}
}

func TestS3ServiceAddress(t *testing.T) {
	for _, tc := range []struct {
		endpoint, host string
		port           int
	}{
		{"", "s3.amazonaws.com", 443},
		{"https://store.example/s3", "store.example", 443},
		{"http://storage.local", "storage.local", 80},
		{"http://[::1]:9876", "::1", 9876},
		{"http://127.0.0.1:9000", "127.0.0.1", 9000},
		{"https://[::2]", "::2", 443},
		{"http://[::1", "-", 0},
		{"http://host:bad", "-", 0},
		{"http://host:", "-", 0},
		{"http://host:65536", "-", 0},
		{"https://host:0", "-", 0},
		{"https://user:secret@host", "-", 0},
		{"https://host?token=private", "-", 0},
		{"https://host#token", "-", 0},
		{"file:///private", "-", 0},
	} {
		if host, port := s3ServiceAddress(tc.endpoint); host != tc.host || port != tc.port {
			t.Errorf("got %s:%d, want %s:%d", host, port, tc.host, tc.port)
		}
	}
}
func TestActiveS3Inventory(t *testing.T) {
	oldCfg, oldViper, oldRows := globalConfig, globalViper, allConfigs
	t.Cleanup(func() { globalConfig, globalViper, allConfigs = oldCfg, oldViper, oldRows })
	t.Setenv("STORAGE_IMPL", "AWS_S3")
	path := filepath.Join(t.TempDir(), "storage.yaml")
	data := "minio:\n  host: minio:9000\ns3:\n  bucket: hidden\n  region_name: us-east-2\n  endpoint_url: https://s3.local:8443/path\n  secret_key: private\n  session_token: token\n  access_key: credential\n"
	if err := os.WriteFile(path, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := Init(path); err != nil {
			t.Fatal(err)
		}
		if globalConfig.StorageEngine.Type != StorageS3 || globalConfig.StorageEngine.S3.Region != "us-east-2" {
			t.Fatal("wrong S3 configuration")
		}
		count := 0
		for _, row := range GetAllConfigs() {
			if row["name"] != "s3" {
				continue
			}
			count++
			extra, ok := row["extra"].(map[string]any)
			if !ok || len(extra) != 1 || extra["store_type"] != "s3" || len(row) != 6 || row["service_type"] != "file_store" || row["host"] != "s3.local" || row["port"] != 8443 {
				t.Fatal("unexpected address or exposed private fields")
			}
		}
		if count != 1 {
			t.Fatal("S3 inventory must be unique")
		}
	}
}
