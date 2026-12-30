//go:build integration

package elasticsearch

import (
	"net/url"
	"os"
	"strings"
	"testing"

	serverconfig "multirag/internal/server/config"
)

func TestGetIndexStatsLive(t *testing.T) {
	endpoint, index := os.Getenv("MULTIRAG_STATS_URL"), os.Getenv("MULTIRAG_STATS_INDEX")
	u, err := url.Parse(endpoint)
	if err != nil || u.Hostname() != "127.0.0.1" || !strings.HasPrefix(index, "multirag_test_") {
		t.Fatal("owned loopback Elasticsearch index required")
	}
	engine, err := NewEngine(serverconfig.ElasticsearchConfig{Hosts: endpoint})
	if err != nil {
		t.Fatal(err)
	}
	for _, item := range []struct {
		indices []string
		want    int
	}{{nil, 0}, {[]string{index + "_absent"}, 0}, {[]string{index}, 1}} {
		rows, err := engine.GetIndexStats(item.indices)
		if err != nil || rows == nil || len(rows) != item.want {
			t.Fatal(rows, err)
		}
		if item.want == 1 {
			row := rows[0]
			if row["index"] != index || row["docs.count"] != "2" || row["status"] != "open" {
				t.Fatal(row)
			}
			for _, field := range []string{"health", "store.size", "dataset.size"} {
				if v, ok := row[field].(string); !ok || v == "" {
					t.Fatalf("missing %s in %v", field, row)
				}
			}
			t.Log("live CAT", row)
		}
	}
}
