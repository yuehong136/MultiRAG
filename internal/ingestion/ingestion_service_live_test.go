package ingestion

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/server"
)

func TestIngestorJetStreamRedelivery(t *testing.T) {
	path, binary := os.Getenv("MULTIRAG_GO_INGESTOR_CONFIG"), os.Getenv("MULTIRAG_GO_INGESTOR_BIN")
	if path == "" || binary == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned PostgreSQL and JetStream fixtures and ingestor binary required")
		}
		t.Skip("requires owned PostgreSQL and JetStream fixtures")
	}
	t.Chdir(filepath.Join("..", ".."))
	if err := server.FromConfigFile(path); err != nil {
		t.Fatal(err)
	}
	cfg := server.GetConfig()
	if cfg.Nats.Host != "127.0.0.1" || cfg.Database.Host != "127.0.0.1" ||
		cfg.Database.Driver != "postgres" || !strings.HasPrefix(cfg.Database.Database, "multirag_batch_g_") {
		t.Fatal("unowned fixtures")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	if err := engine.InitMessageQueueEngine(cfg.TaskExecutor.MessageQueueType); err != nil {
		t.Fatal(err)
	}
	queue := engine.GetMessageQueueEngine()
	defer queue.Close()
	dsn, err := dao.PostgresDSN(cfg.Database)
	if err != nil {
		t.Fatal(err)
	}
	read, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer read.Close()
	conn, err := nats.Connect("nats://" + net.JoinHostPort(cfg.Nats.Host, strconv.Itoa(cfg.Nats.Port)))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	js, err := jetstream.New(conn)
	if err != nil {
		t.Fatal(err)
	}
	const streamName = "MULTIRAG_TASKS"
	const consumerName = "MULTIRAG_CONSUMER"
	stream, err := js.Stream(ctx, streamName)
	if err != nil {
		t.Fatal(err)
	}
	var output bytes.Buffer
	// This test deliberately submits a missing document, so only the
	// Elasticsearch startup handshake is needed. The document round-trip
	// test exercises a real store and actual retrieval.
	endpoint := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/" {
			t.Errorf("unexpected storage operation %s %s", r.Method, r.URL.Path)
			w.WriteHeader(500)
			return
		}
		w.Header().Set("X-Elastic-Product", "Elasticsearch")
		_, _ = w.Write([]byte(`{"version":{"number":"8.11.3"}}`))
	}))
	defer endpoint.Close()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var local map[string]any
	if err := json.Unmarshal(data, &local); err != nil {
		t.Fatal(err)
	}
	local["doc_engine"] = map[string]any{"type": "elasticsearch", "es": map[string]any{"hosts": endpoint.URL}}
	local["minio"] = map[string]any{"host": strings.TrimPrefix(endpoint.URL, "http://")}
	path = filepath.Join(t.TempDir(), "private.json")
	data, err = json.Marshal(local)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	command := exec.CommandContext(ctx, binary, "--ingestor", "--migrate", "-f", path, "-name", "registration-batch-jetstream")
	command.Stdout, command.Stderr = &output, &output
	if err := command.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if command.ProcessState == nil {
			_ = command.Process.Kill()
			_ = command.Wait()
		}
		t.Log(output.String())
	})
	await := func(message string, ready func() bool) {
		t.Helper()
		for !ready() {
			select {
			case <-ctx.Done():
				t.Fatal(message, ctx.Err())
			case <-time.After(50 * time.Millisecond):
			}
		}
	}
	var consumer jetstream.Consumer
	await("consumer and ingestion schema did not become available", func() bool {
		var schemaReady bool
		if err := read.QueryRowContext(ctx, `
			SELECT to_regclass('ingestion_task') IS NOT NULL AND
			       to_regclass('ingestion_task_log') IS NOT NULL
		`).Scan(&schemaReady); err != nil || !schemaReady {
			return false
		}
		var lookupErr error
		consumer, lookupErr = stream.Consumer(ctx, consumerName)
		return lookupErr == nil
	})
	const taskID = "fixture-ingestor-task"
	if _, err := read.ExecContext(ctx, "INSERT INTO ingestion_task (id,user_id,document_id,dataset_id,status) VALUES ($1,'fixture','doc','kb',$2)", taskID, common.IngestionTaskCreated); err != nil {
		t.Fatal(err)
	}
	if _, err := read.ExecContext(ctx, "ALTER TABLE ingestion_task_log ADD CONSTRAINT block_fixture_ingestion_log CHECK (id < 0)"); err != nil {
		t.Fatal(err)
	}
	payload, err := json.Marshal(common.TaskMessage{TaskID: taskID, TaskType: common.TaskTypeIngestionTask})
	if err != nil {
		t.Fatal(err)
	}
	if err := queue.PublishTask(common.IngestionTaskSubject, payload); err != nil {
		t.Fatal(err)
	}
	await("failed SQL write was not redelivered", func() bool {
		info, infoErr := consumer.Info(ctx)
		return infoErr == nil && info.NumRedelivered > 0
	})
	var status string
	var logs int
	if err := read.QueryRowContext(ctx, "SELECT status FROM ingestion_task WHERE id=$1", taskID).Scan(&status); err != nil || status != common.IngestionTaskRunning {
		t.Fatalf("task after failed transaction: %q %v", status, err)
	}
	if err := read.QueryRowContext(ctx, "SELECT count(*) FROM ingestion_task_log WHERE task_id=$1", taskID).Scan(&logs); err != nil || logs != 0 {
		t.Fatalf("failed transaction wrote %d logs: %v", logs, err)
	}
	if _, err := read.ExecContext(ctx, "ALTER TABLE ingestion_task_log DROP CONSTRAINT block_fixture_ingestion_log"); err != nil {
		t.Fatal(err)
	}
	await("durable message did not ACK after SQL committed", func() bool {
		info, infoErr := stream.Info(ctx)
		return infoErr == nil && info.State.Msgs == 0
	})
	if err := read.QueryRowContext(ctx, "SELECT status FROM ingestion_task WHERE id=$1", taskID).Scan(&status); err != nil || status != common.IngestionTaskFailed {
		t.Fatalf("task after retry: %q %v", status, err)
	}
	if err := read.QueryRowContext(ctx, "SELECT count(*) FROM ingestion_task_log WHERE task_id=$1 AND checkpoint LIKE '%task document unavailable%'", taskID).Scan(&logs); err != nil || logs != 1 {
		t.Fatalf("retry produced %d explicit failure logs: %v", logs, err)
	}
	if err := command.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	if err := command.Wait(); err != nil {
		t.Fatal(err)
	}
}
