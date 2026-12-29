package admin

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/engine/nats"
	"multirag/internal/server"
	"multirag/internal/storage"
)

func inventoryConfig(t *testing.T, data string) {
	t.Helper()
	previous := server.GetConfig()
	current := GlobalServerStore
	GlobalServerStore = &ServerStore{servers: map[string]*common.BaseMessage{}}
	t.Cleanup(func() {
		GlobalServerStore = current
		if err := server.Activate(previous); err != nil {
			t.Error(err)
		}
	})
	path := filepath.Join(t.TempDir(), "settings.yaml")
	if err := os.WriteFile(path, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	if err := server.Init(path); err != nil {
		t.Fatal(err)
	}
}

func TestPublicOptionalServiceInventory(t *testing.T) {
	inventoryConfig(t, "clickhouse: {enabled: true, host: analytics, port: 9000, password: private-value, user: private-user}\notel: {enabled: true, host: collector, port: 4318, sample_ratio: 1.0, stdout: true}\n")
	rows, err := serviceTargets(server.GetConfig())
	if err != nil {
		t.Fatal(err)
	}
	found := map[string]string{}
	for _, row := range rows {
		found[row.Name] = row.Type
		data, err := json.Marshal(row)
		if err != nil {
			t.Fatal(err)
		}
		var block map[string]any
		if json.Unmarshal(data, &block) != nil || len(block) != 7 {
			t.Fatal("unexpected public service fields")
		}
		for _, key := range []string{"type", "name", "host", "port", "status", "elapsed", "message"} {
			if _, ok := block[key]; !ok {
				t.Fatal("missing field", key)
			}
		}
		if strings.Contains(string(data), "private") || strings.Contains(string(data), "sample_ratio") || strings.Contains(string(data), "stdout") {
			t.Fatal("exposed private data")
		}
	}
	if found["clickhouse"] != "olap" || found["jaeger"] != "tracing" {
		t.Fatal("missing enabled service", found)
	}
}

func TestOnlyActiveStoreInInventory(t *testing.T) {
	for _, mode := range []string{"minio", "s3"} {
		t.Run(mode, func(t *testing.T) {
			t.Setenv("STORAGE_IMPL", strings.ToUpper(mode))
			inventoryConfig(t, "minio: {host: '127.0.0.1:9000'}\ns3: {region_name: test, endpoint_url: 'https://active.example:9001/private'}\n")
			rows, err := (&Service{}).GetServicesByType(t.Context(), "storage_engine")
			if err != nil || len(rows) != 1 || rows[0].Name != mode || rows[0].Status == "alive" {
				t.Fatal("unexpected file store", rows, err)
			}
			if mode == "s3" && (rows[0].Host != "active.example" || rows[0].Port != 9001) {
				t.Fatal("storage exposed private endpoint", rows)
			}
		})
	}
}

func TestCacheIsSeparateFromQueueAndWorkerHeartbeats(t *testing.T) {
	inventoryConfig(t, "redis: {host: 'localhost:6379', db: 2, password: private}\nnats: {host: localhost, port: 4222}\n")
	svc := &Service{}
	for kind, name := range map[string]string{"cache": "redis", "message_queue": "nats"} {
		rows, err := svc.GetServicesByType(t.Context(), kind)
		if err != nil || len(rows) != 1 || rows[0].Name != name || rows[0].Type != kind || rows[0].Status != "not connected" {
			t.Fatal(rows, err)
		}
		if detail, err := svc.GetService(t.Context(), name); err != nil || detail != rows[0] {
			t.Fatal(detail, err)
		}
	}
	queue := nats.NewNatsEngine("localhost", 4222)
	if queue.Type() != "nats" || queue.CheckStatus() == "CONNECTED" {
		t.Fatal("uninitialized queue reported ready")
	}
	for _, v := range []string{"ingestor", "file_store", "meta_data", "idle", "retrieval"} {
		if rows, err := svc.GetServicesByType(t.Context(), v); err != nil || len(rows) != 0 {
			t.Fatal("unexpected placeholder", v, err)
		}
	}
	configs, err := svc.ListAllConfigs()
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(configs)
	if err != nil || strings.Contains(string(data), "private") || !strings.Contains(string(data), "database") {
		t.Fatal("privileged config projection")
	}
}

func TestServiceNameLookupRejectsCollisions(t *testing.T) {
	inventoryConfig(t, "redis: {host: 'localhost:6379'}\n")
	svc := &Service{}
	for _, name := range []string{"redis-1", "redis-2"} {
		GlobalServerStore.UpdateServerInfo(name, &common.BaseMessage{ServerName: name, ServerType: common.ServerTypeWorker, Host: "user:private@host", Port: -1, Timestamp: time.Now()})
	}
	for _, name := range []string{"redis-2", "redis-1"} {
		item, err := svc.GetService(t.Context(), name)
		if err != nil || item.Name != name || item.Host != "-" || item.Port != 0 || item.Status != "alive" {
			t.Fatal(item, err)
		}
		GlobalServerStore.RemoveStatus(name)
	}
	GlobalServerStore.UpdateServerInfo("redis", &common.BaseMessage{ServerName: "redis", ServerType: common.ServerTypeWorker})
	if _, err := svc.GetService(t.Context(), "redis"); !errors.Is(err, errAmbiguousService) {
		t.Fatal("ambiguous name accepted", err)
	}
	for _, name := range []string{"", "0", "1", "redis-2", "redis ", "Redis", "..", "redis?x", "r/x", "%2e%2e"} {
		if _, err := svc.GetService(t.Context(), name); !errors.Is(err, errServiceNotFound) {
			t.Fatal(name, err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := svc.ListServices(ctx); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestStorageTypeMatchesInstance(t *testing.T) {
	for name, store := range map[string]storage.Storage{"minio": &storage.MinioStorage{}, "s3": &storage.S3Storage{}, "oss": &storage.OSSStorage{}, "gcs": &storage.GCSStorage{}, "memory": &storage.MemoryStorage{}} {
		if name != store.Type() {
			t.Fatal(name)
		}
	}
}
