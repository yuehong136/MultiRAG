package admin

import (
	"encoding/json"
	"strings"
	"testing"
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
