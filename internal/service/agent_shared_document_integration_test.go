//go:build integration

package service

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"multirag/internal/entity"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

func TestAgentExecutionIntegrationSharedDocument(t *testing.T) {
	f := newAgentExecutionFixture(t)
	svc := f.service()
	store := newMemoryAgentUploadStore()
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(old) })
	dsl := json.RawMessage(`{"version":1,"components":{
        "begin":{"obj":{"component_name":"Begin","params":{}},"upstream":[],"downstream":["doc"]},
        "doc":{"obj":{"component_name":"DocGenerator","params":{"output_format":"txt","filename":"report","content":"from {sys.query}","add_timestamp":false}},"upstream":["begin"],"downstream":["message"]},
        "message":{"obj":{"component_name":"Message","params":{"content":["Ready{doc@download}"]}},"upstream":["doc"],"downstream":[]}
    }}`)
	row := f.create(t, svc, f.owner, dsl, "me")
	sessionID := agentTestID()
	key := agentSessionKey(f.owner, row.ID, sessionID)
	f.journal.Event("reserve-shared-document-session", map[string]any{"table": "usr_ai.t_ai_api4conversations", "id": sessionID, "redis_key": key})
	if count, err := f.redisRead.Exists(t.Context(), key).Result(); err != nil || count != 0 {
		t.Fatal("session must start empty")
	}
	f.keys = append(f.keys, key)
	if err := f.db.AutoMigrate(&entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	runID := f.reserveRun(t, svc)
	events := f.run(t, svc, f.owner, row.ID, &AgentRunRequest{Query: "shared document", sessionID: sessionID, shared: true, createSession: true})
	if f.record(t, runID).Status != "succeeded" {
		t.Fatalf("shared workflow failed: %+v", events)
	}
	files, ok := agentEvent(t, events, "message_end").Data["downloads"].([]map[string]any)
	if !ok || len(files) != 1 || files[0]["shared"] != nil {
		t.Fatal("unexpected message download metadata")
	}
	if files[0]["filename"] != "report.txt" || files[0]["mime_type"] == nil || files[0]["size"] == nil {
		t.Fatal("incomplete file descriptor")
	}
	for key := range files[0] {
		switch key {
		case "doc_id", "filename", "mime_type", "size", "url", "preview_url":
		default:
			t.Fatalf("unexpected message download field %q", key)
		}
	}
	var doc string
	var shared bool
	err := f.read.QueryRowContext(t.Context(), `SELECT message->1->'downloads'->0->>'doc_id',(message->1->'downloads'->0->>'shared')::bool FROM t_ai_api4conversations WHERE id=$1 AND dialog_id=$2 AND user_id=$3 AND source='agent'`, sessionID, row.ID, f.owner).Scan(&doc, &shared)
	if err != nil || !shared || doc == "" || files[0]["doc_id"] != doc {
		t.Fatalf("missing trusted generated download: %v", err)
	}
	mime, ok := files[0]["mime_type"].(string)
	if !ok || !strings.HasPrefix(mime, "text/plain") || files[0]["url"] != utility.AgentAttachmentDownloadPath(doc, "txt", mime, "report.txt") || files[0]["preview_url"] != utility.AgentAttachmentPreviewPath(doc, "txt", mime) {
		t.Fatal("download or preview did not resolve to the generated file")
	}
	reader := NewAttachmentService()
	data, err := reader.DownloadSharedAttachment(t.Context(), f.owner, row.ID, sessionID, doc)
	if err != nil || !strings.Contains(string(data), "from shared document") {
		t.Fatalf("generated download: %v", err)
	}
	for _, args := range [][]string{{f.team, row.ID, sessionID, doc}, {f.owner, agentTestID(), sessionID, doc}, {f.owner, row.ID, agentTestID(), doc}, {f.owner, row.ID, sessionID, agentTestID()}} {
		if _, err := reader.DownloadSharedAttachment(t.Context(), args[0], args[1], args[2], args[3]); !errors.Is(err, ErrAgentFileUnavailable) {
			t.Fatalf("unrelated share accepted: %v", err)
		}
	}
	f.journal.Event("verified-shared-document", map[string]any{"session": sessionID, "document": doc})
}
