package engine

import (
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"multirag/internal/server"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/testsupport"
	"multirag/internal/tokenizer"
)

func TestEngineInitializationAndRetry(t *testing.T) {
	t.Setenv("DOC_ENGINE", "elasticsearch")
	previous := server.GetConfig()
	if err := server.Activate(nil); err != nil {
		t.Fatal(err)
	}
	before := tokenizer.EngineType()
	t.Cleanup(func() {
		if err := Close(); err != nil {
			t.Error(err)
		}
		tokenizer.SetEngineType(before)
		if err := server.Activate(previous); err != nil {
			t.Error(err)
		}
	})
	if Init() == nil || InitMessageQueueEngine() == nil {
		t.Fatal("missing process configuration was accepted")
	}
	for _, kind := range []serverconfig.EngineType{"", serverconfig.EngineElasticsearch, serverconfig.EngineInfinity, serverconfig.EngineSereneDB, serverconfig.EngineMilvus} {
		if InitWithConfig(serverconfig.DocEngineConfig{Type: kind}) == nil {
			t.Fatalf("opened unconfigured %q", kind)
		}
	}
	broken := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Elastic-Product", "Elasticsearch")
		w.WriteHeader(http.StatusForbidden)
	}))
	if InitWithConfig(serverconfig.DocEngineConfig{Type: serverconfig.EngineElasticsearch, ES: &serverconfig.ElasticsearchConfig{Hosts: broken.URL}}) == nil {
		t.Fatal("unsuccessful startup was published")
	}
	if Get() != nil || GetEngineType() != "" || tokenizer.EngineType() != before {
		t.Fatal("failed initialization changed active settings")
	}
	api := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Elastic-Product", "Elasticsearch")
		fmt.Fprint(w, "{}")
	}))
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(path, []byte(fmt.Sprintf("es: {hosts: %q}\n", api.URL)), 0600); err != nil {
		t.Fatal(err)
	}
	if err := server.Init(path); err != nil {
		t.Fatal(err)
	}
	if InitMessageQueueEngine() == nil || GetMessageQueueEngine() != nil {
		t.Fatal("missing queue type opened a connection")
	}
	if err := server.Init(path, func(v *serverconfig.Settings) { v.Ingestor.MQType = "nats"; v.NATS.Port = 65536 }); err != nil {
		t.Fatal(err)
	}
	if InitMessageQueueEngine() == nil || GetMessageQueueEngine() != nil {
		t.Fatal("invalid NATS endpoint was published")
	}
	if err := Init(); err != nil {
		t.Fatal(err)
	}
	active := Get()
	if active == nil || GetEngineType() != EngineElasticsearch || tokenizer.EngineType() != "elasticsearch" {
		t.Fatal("engine and tokenizer disagree")
	}
	if InitWithConfig(serverconfig.DocEngineConfig{Type: serverconfig.EngineInfinity}) == nil {
		t.Fatal("replaced an active backend")
	}
	var wg sync.WaitGroup
	for range 12 {
		wg.Go(func() {
			if Init() != nil || Get() != active || GetEngineType() != EngineElasticsearch {
				t.Error("duplicate initialization changed engine")
			}
		})
	}
	wg.Wait()
	if err := Close(); err != nil {
		t.Fatal(err)
	}
	if Get() != nil || GetEngineType() != "" || tokenizer.EngineType() != "" {
		t.Fatal("engine selection survived close")
	}
	if err := Init(); err != nil {
		t.Fatal(err)
	}
	if Get() == active {
		t.Fatal("restarted with closed engine")
	}
}
