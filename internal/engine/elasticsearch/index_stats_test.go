package elasticsearch

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	serverconfig "multirag/internal/server/config"
)

func TestGetIndexStats(t *testing.T) {
	for _, test := range []struct {
		status int
		body   string
		want   int
	}{
		{200, `[{"index":"one","docs.count":"0","store.size":"0b","dataset.size":"0b"}]`, 1},
		{404, "missing", 0}, {403, "private-diagnostic", -1}, {200, "null", -1}, {200, "[{}]", -1}, {200, "invalid", -1},
	} {
		api := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("X-Elastic-Product", "Elasticsearch")
			if r.URL.Path == "/" {
				fmt.Fprint(w, "{}")
				return
			}
			if r.URL.Path != "/_cat/indices/one,two" || r.URL.Query().Get("format") != "json" || r.URL.Query().Get("h") != "index,health,status,docs.count,store.size,dataset.size" {
				t.Error("unexpected CAT request")
			}
			w.WriteHeader(test.status)
			fmt.Fprint(w, test.body)
		}))
		engine, err := NewEngine(serverconfig.ElasticsearchConfig{Hosts: api.URL})
		if err != nil {
			t.Fatal(err)
		}
		rows, err := engine.GetIndexStats([]string{"one", "two"})
		api.Close()
		if test.want < 0 {
			if err == nil || strings.Contains(err.Error(), "private-diagnostic") {
				t.Fatal("invalid CAT response accepted or disclosed")
			}
		} else if err != nil || rows == nil || len(rows) != test.want {
			t.Fatal(rows, err)
		}
	}
}
