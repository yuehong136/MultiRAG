package handler

import (
	"bytes"
	"encoding/json"
	"github.com/alicebob/miniredis/v2"
	"github.com/gin-gonic/gin"
	"github.com/redis/go-redis/v9"
	"multirag/internal/entity"
	"multirag/internal/ingestion/testutil"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"net/http/httptest"
	"testing"
)

func TestTaskPatchBodyAndID(t *testing.T) {
	for _, body := range []string{`{}`, `{"action":"start"}`, `{"action":null}`, `{"action":"stop","user_id":"fake"}`, `{"action":"stop"} {}`} {
		writer := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(writer)
		c.Request = httptest.NewRequest("PATCH", "/api/v1/tasks/task", bytes.NewBufferString(body))
		NewTaskHandler(nil).Update(c)
		var response struct{ Code int }
		if err := json.Unmarshal(writer.Body.Bytes(), &response); err != nil || response.Code != 110 {
			t.Fatalf("invalid body accepted: %s", body)
		}
	}
	writer := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(writer)
	c.Request = httptest.NewRequest("POST", "/api/v1/tasks/bad/cancel", nil)
	c.Set("user", &entity.User{ID: "owner"})
	c.Params = gin.Params{{Key: "task_id", Value: "bad id"}}
	// POST checks opaque external session IDs against their Redis binding.
	// An unbound ID must still be rejected without writing a cancellation.
	db := testutil.SetupTestDB(t, &entity.Task{})
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	journal := testsupport.NewCase(t)
	journal.Event("reserve-task-session-test", map[string]any{"host": "127.0.0.1", "port": "ephemeral"})
	server := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: server.Addr()})
	defer client.Close()
	h := NewTaskHandler(service.NewTaskService(db, client))
	h.Cancel(c)
	if len(server.Keys()) != 0 {
		t.Fatal("unbound session created a cancellation key")
	}
	var response struct{ Code int }
	if err := json.Unmarshal(writer.Body.Bytes(), &response); err != nil || response.Code != 110 {
		t.Fatal("invalid task id accepted")
	}
}
