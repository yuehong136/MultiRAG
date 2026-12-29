package router

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"multirag/internal/common"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/handler"
	ingestion "multirag/internal/ingestion/service"
	"multirag/internal/ingestion/testutil"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

type memoryESStore interface {
	engine.DocEngine
	types.MemoryMessageStore
	InsertMemoryMessage(context.Context, string, string, map[string]any) ([]string, error)
}

type interruptedMemoryStore struct {
	memoryESStore
	interrupted atomic.Bool
}

func (store *interruptedMemoryStore) InsertMemoryMessage(ctx context.Context, index, mem string, row map[string]any) ([]string, error) {
	if row["message_type"] == "episodic" && store.interrupted.CompareAndSwap(false, true) {
		return nil, errors.New("interrupted store")
	}
	return store.memoryESStore.InsertMemoryMessage(ctx, index, mem, row)
}

type memoryPublisher struct {
	queue   engine.MessageQueue
	offline atomic.Bool
}

func (p *memoryPublisher) PublishTaskMessage(subject string, msg common.TaskMessage) error {
	if p.offline.Load() {
		return errors.New("offline")
	}
	if subject != common.IngestionTaskSubject || msg.TaskType != common.TaskTypeMemory || msg.TaskID == "" || msg.AttemptID != "" || msg.DatasetCommitID != "" {
		return errors.New("unexpected memory wake-up")
	}
	data, err := json.Marshal(msg)
	if err != nil {
		return err
	}
	return p.queue.PublishTask(subject, data)
}

func TestMemoryExtractionScratch(t *testing.T) {
	f, store, es := memoryHTTPFixture(t)
	ctx := t.Context()
	broker := testutil.SetupNatsEngine(t)
	publisher := &memoryPublisher{queue: broker}
	interrupted := &interruptedMemoryStore{memoryESStore: store}
	memories := service.NewMemoryServiceWithQueue(interrupted, f.Redis, f.Prefix).WithTaskPublisher(publisher)
	tasks := service.NewMemoryMessageService(memories)
	f.router.memoryHandler = handler.NewMemoryHandler(memories)
	call := f.serve(t)
	var chats, raws, batches atomic.Int32
	chat := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		chats.Add(1)
		var body struct {
			Model       string
			Messages    []map[string]string
			Temperature float64
		}
		if r.URL.Path != "/v1/chat/completions" || json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "gpt-4o-mini" || len(body.Messages) != 3 || body.Messages[0]["content"] != "extract only facts" || body.Messages[1]["content"] != "reply as JSON" || !strings.Contains(body.Messages[2]["content"], "Conversation: User Input: fixture\nAgent Response: ok\nConversation Time: ") || !strings.Contains(body.Messages[2]["content"], "Current Time: ") || body.Temperature != 0.2 {
			t.Error("unexpected model binding, prompts or reference time")
			http.Error(w, "bad request", 400)
			return
		}
		output := `{"semantic":[{"id":123,"source_id":1,"content":"青海湖位于青海省","valid_at":"2020-01-02T03:04:05+08:00"}],"episodic":[{"content":"Visited in June","invalid_at":"2030-06-02"}],"procedural":[{"content":"not requested"}]}`
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"choices":[{"index":0,"message":{"role":"assistant","content":%q},"finish_reason":"stop"}]}`, output)
	}))
	tei := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct{ Inputs []string }
		if r.URL.Path != "/embed" || json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("invalid embedding request")
			http.Error(w, "bad", 400)
			return
		}
		switch {
		case len(body.Inputs) == 1 && body.Inputs[0] == "User Input: fixture\nAgent Response: ok":
			raws.Add(1)
			fmt.Fprint(w, "[[1,0,0,0]]")
		case len(body.Inputs) == 2 && body.Inputs[0] == "青海湖位于青海省" && body.Inputs[1] == "Visited in June":
			batches.Add(1)
			fmt.Fprint(w, "[[0,1,0,0],[0,0,1,0]]")
		default:
			t.Error("unexpected embedding batch")
			http.Error(w, "bad request", 400)
		}
	}))
	name, kind := "memory-extract-tei", "embedding"
	t.Setenv("COMPOSE_PROFILES", "tei-cpu")
	t.Setenv("TEI_MODEL", name)
	t.Setenv("TEI_BASE_URL", tei.URL)
	extra, err := service.EncodeProviderInstanceExtra("default", chat.URL+"/v1")
	if err != nil {
		t.Fatal(err)
	}
	provider, instance, model := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	embed := &entity.TenantLLM{TenantID: f.owner, LLMFactory: "Builtin", LLMName: &name, ModelType: &kind, Status: "1"}
	for _, record := range []any{
		&entity.TenantModelProvider{ID: provider, TenantID: f.owner, ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: instance, ProviderID: provider, InstanceName: "test", APIKey: utility.GenerateUUID(), Status: "active", Extra: extra},
		&entity.TenantModel{ID: model, ProviderID: provider, InstanceID: instance, ModelName: "gpt-4o-mini", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: "{}"},
		embed,
	} {
		if err := f.DB.Create(record).Error; err != nil {
			t.Fatal(err)
		}
	}
	memory := f.Prefix + "bank"
	if err := f.DB.Create(&entity.Memory{ID: memory, TenantID: f.owner, Name: memory, MemoryType: 7, Permissions: "me", TenantEmbdID: new(fmt.Sprint(embed.ID)), TenantLLMID: &model, LLMID: "wrong@fallback", SystemPrompt: new("extract only facts"), UserPrompt: new("reply as JSON"), Temperature: 0.2}).Error; err != nil {
		t.Fatal(err)
	}
	stream, counter := f.Prefix+"te.0.common", f.Prefix+"id_generator:memory"
	if err := f.Redis.XAdd(ctx, &redis.XAddArgs{Stream: stream, Values: map[string]any{"message": "other task"}}).Err(); err != nil {
		t.Fatal(err)
	}
	if err := f.Redis.Set(ctx, counter, "9007199254740992", 0).Err(); err != nil {
		t.Fatal(err)
	}
	body := fmt.Sprintf(`{"memory_id":%q,"agent_id":"agent","session_id":"session","user_id":"external","user_input":"fixture","agent_response":"ok"}`, memory)
	call("POST", "messages", f.foreign, body, false)
	call("POST", "messages", f.key, body, true)
	const source = "9007199254740993"
	var id, actor, tenant string
	var initial float64
	if err := f.Read.QueryRow("SELECT t.id,m.actor_id,m.tenant_id,t.progress FROM memory_tasks m JOIN t_ai_tasks t ON t.id=m.task_id WHERE t.digest=$1", source).Scan(&id, &actor, &tenant, &initial); err != nil || actor != f.owner || tenant != f.owner || initial != 0 {
		t.Fatal("task binding", err)
	}
	worker := ingestion.NewIngestorWithQueue("memory", 2, broker, memories)
	done := make(chan error, 1)
	go func() { done <- worker.Start() }()
	stopped := false
	stop := func() {
		if stopped {
			return
		}
		stopped = true
		deadline, cancel := context.WithTimeout(context.Background(), 6*time.Second)
		defer cancel()
		if err := worker.Stop(deadline); err != nil {
			t.Fatal(err)
		}
		select {
		case err := <-done:
			if err != nil {
				t.Fatal(err)
			}
		case <-deadline.Done():
			t.Fatal("memory worker did not stop")
		}
	}
	defer stop()
	wait := func(state string, progress float64) {
		t.Helper()
		deadline := time.Now().Add(30 * time.Second)
		var got, checkpoint string
		var p float64
		var retry int64
		for {
			if err := f.Read.QueryRow("SELECT m.state,t.progress,m.retry_at,m.checkpoint FROM memory_tasks m JOIN t_ai_tasks t ON t.id=m.task_id WHERE m.task_id=$1", id).Scan(&got, &p, &retry, &checkpoint); err != nil {
				t.Fatal(err)
			}
			if got == state && p == progress && (state == entity.MemoryCompleted && checkpoint == "" || state == entity.MemoryExtracted && retry > 0 && checkpoint != "") {
				return
			}
			if time.Now().After(deadline) || got == entity.MemoryFailed {
				t.Fatalf("memory state %s progress %v retry %v calls %d/%d/%d", got, p, retry, chats.Load(), raws.Load(), batches.Load())
			}
			time.Sleep(80 * time.Millisecond)
		}
	}
	wait(entity.MemoryExtracted, 0.6)
	if !interrupted.interrupted.Load() {
		t.Fatal("partial write fault did not fire")
	}
	if err := f.DB.Model(&entity.MemoryTask{}).Where("task_id=?", id).Update("retry_at", 0).Error; err != nil {
		t.Fatal(err)
	}
	if err := tasks.ReconcileMemoryTasks(ctx, 10); err != nil {
		t.Fatal(err)
	}
	wait(entity.MemoryCompleted, 1)
	stop()
	if ack, err := tasks.HandleSaveToMemoryTask(ctx, id); err != nil || !ack {
		t.Fatal("terminal redelivery", err)
	}
	if chats.Load() != 1 || raws.Load() != 1 || batches.Load() != 2 || f.Redis.Get(ctx, counter).Val() != "9007199254740995" {
		t.Fatal("replay regenerated memories", chats.Load(), raws.Load(), batches.Load())
	}
	for i, typ := range []string{"semantic", "episodic"} {
		n := fmt.Sprint(9007199254740994 + i)
		status, data := es("GET", "/_doc/"+memory+"_"+n)
		var doc struct {
			Source map[string]any `json:"_source"`
		}
		dec := json.NewDecoder(strings.NewReader(string(data)))
		dec.UseNumber()
		if status != 200 || dec.Decode(&doc) != nil || doc.Source["message_type_kwd"] != typ || fmt.Sprint(doc.Source["source_id"]) != source || doc.Source["user_id"] != "external" || doc.Source["session_id"] != "session" || doc.Source["q_4_vec"] == nil {
			t.Fatal("ES extraction readback", typ, status)
		}
		if i == 0 && (doc.Source["valid_at"] != "2020-01-02 03:04:05" || doc.Source["tokenized_content_ltks"] == doc.Source["content_ltks"]) {
			t.Fatal("timestamp or search tokens")
		}
		if i == 1 && doc.Source["invalid_at"] != "2030-06-02 00:00:00" {
			t.Fatal("expiry")
		}
		row := call("GET", "messages/"+memory+":"+n+"/content", f.jwt, "", true).(map[string]any)
		if row["message_id"] != n || row["source_id"] != source || row["message_type"] != typ {
			t.Fatal("extraction details")
		}
	}
	data := call("GET", "memories/"+memory, f.jwt, "", true).(map[string]any)
	list := data["messages"].(map[string]any)["message_list"].([]any)
	if len(list) != 1 || len(list[0].(map[string]any)["extract"].([]any)) != 2 || list[0].(map[string]any)["task"].(map[string]any)["progress"] != float64(1) {
		t.Fatal("HTTP extract grouping")
	}
	entries, err := f.Redis.XRange(ctx, stream, "-", "+").Result()
	if err != nil || len(entries) != 1 || entries[0].Values["message"] != "other task" {
		t.Fatal("changed unrelated Python delivery")
	}
	// An unavailable broker must not cause a second publish to the Python
	// consumer. Use the independently committed task to exercise stale delivery.
	publisher.offline.Store(true)
	appendUnpublished := func() string {
		t.Helper()
		call("POST", "messages", f.key, body, false)
		var job string
		if err := f.Read.QueryRow("SELECT task_id FROM memory_tasks WHERE memory_id=$1 AND source_id=$2 AND state='pending'", memory, f.Redis.Get(ctx, counter).Val()).Scan(&job); err != nil {
			t.Fatal("missing durable retry", err)
		}
		return job
	}
	exec := func(sql string, args ...any) {
		t.Helper()
		if err := f.DB.Exec(sql, args...).Error; err != nil {
			t.Fatal(err)
		}
	}
	run := func(job, state string, progress float64) {
		t.Helper()
		if ack, err := tasks.HandleSaveToMemoryTask(ctx, job); err != nil || !ack {
			t.Fatal("unsettled task", err)
		}
		var projected float64
		var got, msg, checkpoint string
		if err := f.Read.QueryRow("SELECT state,progress,progress_msg,checkpoint FROM memory_tasks m JOIN t_ai_tasks t ON t.id=m.task_id WHERE t.id=$1", job).Scan(&got, &projected, &msg, &checkpoint); err != nil || got != state || projected != progress || checkpoint != "" || strings.Contains(msg, "fixture") {
			t.Fatal("task state", state, got, projected, err)
		}
	}
	revoked := appendUnpublished()
	exec("UPDATE t_ai_users SET status='0' WHERE id=?", f.owner)
	run(revoked, entity.MemoryFailed, -1)
	exec("UPDATE t_ai_users SET status='1' WHERE id=?", f.owner)
	forgotten := appendUnpublished()
	call("DELETE", "messages/"+memory+":"+f.Redis.Get(ctx, counter).Val(), f.jwt, "", true)
	run(forgotten, entity.MemoryFailed, -1)
	for _, test := range []string{"disabled", "foreign"} {
		job := appendUnpublished()
		if test == "disabled" {
			if err := f.DB.Model(&entity.TenantModel{}).Where("id=?", model).Update("status", "disabled").Error; err != nil {
				t.Fatal(err)
			}
		} else {
			if err := f.DB.Model(&entity.TenantModelProvider{}).Where("id=?", provider).Update("tenant_id", f.Prefix+"other").Error; err != nil {
				t.Fatal(err)
			}
		}
		for i := 0; i < 3; i++ {
			exec("UPDATE memory_tasks SET retry_at=0 WHERE task_id=?", job)
			if i == 2 {
				run(job, entity.MemoryFailed, -1)
			} else {
				run(job, entity.MemoryPending, 0.15)
			}
		}
		if err := f.DB.Model(&entity.TenantModel{}).Where("id=?", model).Update("status", "active").Error; err != nil {
			t.Fatal(err)
		}
	}
	exec("UPDATE t_ai_memories SET memory_type=1 WHERE id=?", memory)
	rawJob := appendUnpublished()
	run(rawJob, entity.MemoryCompleted, 1)
	if chats.Load() != 1 || batches.Load() != 2 || f.Redis.XLen(ctx, stream).Val() != 1 {
		t.Fatal("untrusted retry reached provider or Redis")
	}

}
