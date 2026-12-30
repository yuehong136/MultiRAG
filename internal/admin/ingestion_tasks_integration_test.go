//go:build integration

package admin

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"multirag/internal/cli"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	ingestion "multirag/internal/ingestion/service"
	"multirag/internal/server"
	"multirag/internal/service"
)

func TestAdminIngestionOperationsIntegration(t *testing.T) {
	f := newAdminFixture(t)
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	path := os.Getenv("MULTIRAG_GO_ADMIN_NATS_CONFIG")
	if path == "" {
		t.Fatal("owned JetStream fixture required")
	}
	if err := server.Init(path); err != nil {
		t.Fatal(err)
	}
	cfg := server.GetConfig()
	if cfg.NATS().Host != "127.0.0.1" || cfg.Ingestor().MQType != "nats" {
		t.Fatal("local JetStream fixture required")
	}
	if err := f.db.AutoMigrate(&entity.IngestionTask{}, &entity.IngestionTaskLog{}); err != nil {
		t.Fatal(err)
	}
	for _, table := range []string{"ingestion_tasklet", "ingestion_tasklet_log"} {
		if f.db.Migrator().HasTable(table) {
			t.Fatalf("unexpected obsolete table %s", table)
		}
	}
	create := func(record any) {
		t.Helper()
		if err := f.db.Create(record).Error; err != nil {
			t.Fatal(err)
		}
	}
	for id, status := range map[string]string{"queued": "CREATED", "running": "RUNNING", "finished": "COMPLETED", "failed": "FAILED", "waiting": "STOPPING"} {
		create(&entity.IngestionTask{ID: id, UserID: "member", DocumentID: "doc-" + id, DatasetID: "kb", Status: status})
	}
	create(&entity.IngestionTaskLog{TaskID: "finished", Checkpoint: entity.JSONMap{"current_step": 3, "files": []string{"b", "a", "b"}}})
	create(&entity.IngestionTaskLog{TaskID: "failed", Checkpoint: entity.JSONMap{"error": "executor unavailable"}})
	snapshot := func() string {
		t.Helper()
		var result string
		if err := f.reader.QueryRow("SELECT json_agg(t ORDER BY id)::text FROM ingestion_task t").Scan(&result); err != nil {
			t.Fatal(err)
		}
		return result
	}
	statusOf := func(id string) string {
		t.Helper()
		var status string
		if err := f.reader.QueryRow("SELECT status FROM ingestion_task WHERE id=$1", id).Scan(&status); err != nil {
			t.Fatal(err)
		}
		return status
	}
	rows := func(text string) []map[string]any {
		t.Helper()
		resp, err := f.command(t, text)
		if err != nil {
			t.Fatal(err)
		}
		return resp.(*cli.CommonResponse).Data
	}
	listed := rows("LIST INGESTION TASKS;")
	if len(listed) != 5 {
		t.Fatal(listed)
	}
	for _, row := range listed {
		if row["user_id"] != "member" || row["user"] != "member@example.invalid" || row["document_id"] != "doc-"+row["id"].(string) {
			t.Fatal(row)
		}
		if row["id"] == "finished" {
			if row["step"] != 3.0 {
				t.Fatal(row)
			}
		} else if _, ok := row["step"]; ok {
			t.Fatal("unexpected step", row)
		}
	}
	token := f.client.AdminServerClient.LoginToken
	before := snapshot()
	for _, verb := range []string{"LIST", "STOP", "REMOVE"} {
		for _, suffix := range []string{"", " 'running'"} {
			_, err := f.command(t, verb+" USER 'member@example.invalid' INGESTION TASKS"+suffix+";")
			if err == nil || !strings.Contains(err.Error(), "not supported") {
				t.Fatal(verb, err)
			}
		}
	}
	for _, method := range []string{"GET", "PUT", "DELETE"} {
		for _, filter := range []string{`{"email":"member@example.invalid"}`, `{"status":"RUNNING"}`} {
			result := f.request(t, method, "/ingestion/tasks", filter, token, 200)
			notice := result["data"].([]any)[0].(map[string]any)
			if !strings.Contains(fmt.Sprint(notice["error"]), "not supported") {
				t.Fatal(result)
			}
		}
		f.request(t, method, "/ingestion/tasks", "{", token, 400)
		f.request(t, method, "/ingestion/tasks", `{"typo":"a"}`, token, 400)
		f.request(t, method, "/ingestion/tasks?status=RUNNING", `{"tasks":["queued"]}`, token, 400)
		f.request(t, method, "/ingestion/tasks", "", "", 401)
		f.request(t, method, "/ingestion/tasks", `{"tasks":["queued"]}`, f.userToken, 403)
	}
	for _, method := range []string{"PUT", "DELETE"} {
		data := f.request(t, method, "/ingestion/tasks", `{"tasks":["queued"],"status":"CREATED"}`, token, 200)
		if !strings.Contains(fmt.Sprint(data["data"]), "not supported") {
			t.Fatal(data)
		}
		for _, filter := range []string{`{"tasks":["queued"],"status":null}`, `{"tasks":["queued"],"email":null}`} {
			f.request(t, method, "/ingestion/tasks", filter, token, 400)
		}
		f.request(t, method, "/ingestion/tasks", "{}", token, 400)
	}
	if snapshot() != before {
		t.Fatal("denied or conditional operations mutated stored tasks")
	}
	t.Log("list returned five task rows; conditional and denied requests preserved the SQL snapshot")
	result := rows("STOP INGESTION TASKS 'queued failed';")
	if result[0]["status"] != "STOPPED" || result[1]["status"] != "FAILED" || statusOf("queued") != "STOPPED" {
		t.Fatal(result)
	}
	// Exercise a failed publish against our own closed connection.
	if err := engine.InitMessageQueueEngine(); err != nil {
		t.Fatal(err)
	}
	assertQueue := func(want string) {
		t.Helper()
		details, err := (&Service{}).GetService(t.Context(), "nats")
		status, _ := service.GetComponentsHealthz(t.Context())
		if (status.MessageQueue == "ok") != (want == "CONNECTED") {
			t.Fatal(status)
		}
		if err != nil || details.Status != map[string]string{"CONNECTED": "alive", "CLOSED": "timeout"}[want] || details.Name != "nats" || details.Type != "message_queue" || engine.GetMessageQueueEngine().CheckStatus() != want {
			t.Fatalf("NATS status: %v, want %s, err=%v", details, want, err)
		}
	}
	assertQueue("CONNECTED")
	if err := engine.GetMessageQueueEngine().Close(); err != nil {
		t.Fatal(err)
	}
	assertQueue("CLOSED")
	_, err := f.command(t, "STOP INGESTION TASKS 'running';")
	if err == nil || statusOf("running") != "STOPPING" {
		t.Fatal("failed notification did not preserve stop intent", err)
	}
	if err = engine.InitMessageQueueEngine(); err != nil {
		t.Fatal(err)
	}
	defer engine.GetMessageQueueEngine().Close()
	conn, err := nats.Connect("nats://" + net.JoinHostPort(cfg.NATS().Host, strconv.Itoa(cfg.NATS().Port)))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	js, err := jetstream.New(conn)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 12*time.Second)
	defer cancel()
	stream, err := js.Stream(ctx, "MULTIRAG_TASKS")
	if err != nil {
		t.Fatal(err)
	}
	info, err := stream.Info(ctx)
	if err != nil || info.State.Msgs != 0 {
		t.Fatal("expected empty owned stream", err)
	}
	lastSeq := info.State.LastSeq
	for _, method := range []string{"PUT", "DELETE"} {
		f.request(t, method, "/ingestion/tasks", `{"tasks":["running"],"email":"member@example.invalid"}`, token, 200)
	}
	if info, err = stream.Info(ctx); err != nil || info.State.LastSeq != lastSeq || info.State.Msgs != 0 {
		t.Fatal("conditional request published to the queue", err)
	}
	result = rows("STOP INGESTION TASKS 'running';")
	if result[0]["status"] != "STOPPING" {
		t.Fatal(result)
	}
	info, err = stream.Info(ctx)
	if err != nil || info.State.Msgs != 1 {
		t.Fatal("stop publication missing", err)
	}
	msg, err := stream.GetMsg(ctx, info.State.LastSeq)
	if err != nil {
		t.Fatal(err)
	}
	var notification common.TaskMessage
	if json.Unmarshal(msg.Data, &notification) != nil || msg.Subject != common.IngestionTaskSubject || notification.TaskID != "running" || notification.TaskType != common.TaskTypeIngestionTask {
		t.Fatal("invalid task notification")
	}
	worker := ingestion.NewIngestor("admin-stop-fixture", 1)
	done := make(chan error, 1)
	go func() { done <- worker.Start() }()
	defer func() {
		stop, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := worker.Stop(stop); err != nil {
			t.Error(err)
		}
		select {
		case err := <-done:
			if err != nil {
				t.Error(err)
			}
		case <-time.After(4 * time.Second):
			t.Error("ingestor did not exit")
		}
	}()
	for {
		info, err = stream.Info(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if info.State.Msgs == 0 && statusOf("running") == "STOPPED" {
			break
		}
		select {
		case <-ctx.Done():
			t.Fatal("stop was not consumed and acknowledged", ctx.Err())
		case <-time.After(30 * time.Millisecond):
		}
	}
	t.Log("CREATED -> STOPPED; RUNNING -> STOPPING survived queue failure; retry published typed tasks.MULTIRAG message; ingestor committed STOPPED and acknowledged")
	records := rows("REMOVE INGESTION TASKS 'queued waiting missing';")
	if records[0]["remove"] != "success" || !strings.Contains(fmt.Sprint(records[1]["remove"]), "executing") || !strings.Contains(fmt.Sprint(records[2]["remove"]), "fail:") {
		t.Fatal(records)
	}
	var count int
	if err = f.reader.QueryRow("SELECT count(*) FROM ingestion_task WHERE id='queued'").Scan(&count); err != nil || count != 0 || statusOf("waiting") != "STOPPING" {
		t.Fatal("delete readback", count, err)
	}
	wrong := "other"
	d := dao.NewIngestionTaskDAO()
	if _, err = d.Delete(t.Context(), dao.DB, "finished", &wrong); err == nil {
		t.Fatal("owner check passed")
	}
	files, err := d.Delete(t.Context(), dao.DB, "finished", nil)
	if err != nil || strings.Join(files.FilesToDelete, ",") != "a,b" {
		t.Fatal(files, err)
	}
	if err = f.reader.QueryRow("SELECT count(*) FROM ingestion_task_log WHERE task_id='finished'").Scan(&count); err != nil || count != 1 {
		t.Fatal("target log retention", count, err)
	}
	if err = f.db.Migrator().DropTable(&entity.IngestionTaskLog{}); err != nil {
		t.Fatal(err)
	}
	f.request(t, "GET", "/ingestion/tasks", "", token, 500)
	records = rows("REMOVE INGESTION TASKS 'failed';")
	if !strings.Contains(fmt.Sprint(records[0]["remove"]), "fail:") || statusOf("failed") != "FAILED" {
		t.Fatal("failed removal changed task", records)
	}
	t.Log("mixed remove returned per-ID outcomes; retained logs and task file manifest inspected; SQL failure rolled back deletion")
}
