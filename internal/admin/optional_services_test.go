package admin

import (
	"encoding/json"

	"strings"
	"testing"

	serverconfig "multirag/internal/server/config"
)

func TestPublicOptionalServiceInventory(t *testing.T) {
	raw := []map[string]any{
		{"id": 9, "service_type": "task_executor"},
		{"id": 20, "name": "clickhouse", "port": 9000, "host": "analytics", "service_type": "olap", "password": "private-value", "user": "private-user"},
		{"id": 30, "name": "jaeger", "port": 4318, "host": "collector", "service_type": "tracing", "sample_ratio": 1.0, "stdout": true},
	}
	rows := visibleServiceConfigs(raw)
	if len(rows) != 2 || rows[0]["id"] != 0 || rows[1]["id"] != 1 || raw[1]["id"] != 20 {
		t.Fatal("discontinuous or mutated service IDs")
	}
	for i, row := range rows {
		data, err := json.Marshal(publicServiceConfig(row))
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(data), "private") || strings.Contains(string(data), "sample_ratio") || strings.Contains(string(data), "stdout") {
			t.Fatalf("exposed private service fields for row %d", i)
		}
	}
}

func TestOnlyActiveFileStoreHasPublicID(t *testing.T) {
	raw := []map[string]any{
		{"id": 6, "service_type": "file_store", "name": "minio", "extra": map[string]any{"store_type": "minio"}},
		{"id": 7, "service_type": "retrieval", "name": "elasticsearch"},
		{"id": 8, "service_type": "file_store", "name": "s3", "extra": map[string]any{"store_type": "s3"}},
	}
	for _, tc := range []struct {
		mode  serverconfig.StorageType
		names []string
	}{
		{serverconfig.StorageMinio, []string{"minio", "elasticsearch"}},
		{serverconfig.StorageS3, []string{"elasticsearch", "s3"}},
		{serverconfig.StorageOSS, []string{"elasticsearch"}},
	} {
		items := selectedServiceConfigs(raw, tc.mode)
		if len(items) != len(tc.names) {
			t.Fatal("unexpected public services", items)
		}
		for i, name := range tc.names {
			if items[i]["id"] != i || items[i]["name"] != name {
				t.Errorf("public service %d mismatch %v", i, items)
			}
		}
	}
	if raw[0]["id"] != 6 || raw[2]["id"] != 8 {
		t.Fatal("source configuration was mutated")
	}
}
