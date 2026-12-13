package service

import (
	"encoding/json"
	"errors"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
	"strings"
	"testing"

	"multirag/internal/entity"
)

func TestSessionHistoryKeepsPrologueAndReferences(t *testing.T) {
	svc := &ChatSessionService{}
	for _, source := range []string{
		`[{"role":"assistant","content":"hello"},{"role":"user","id":"old"}]`,
		`{"messages":[{"role":"assistant","content":"hello"},{"role":"user","id":"old"}]}`,
	} {
		session := &entity.ChatSession{Message: json.RawMessage(source), Reference: json.RawMessage(`[{"chunks":[{"id":"a","document_id":"doc","dataset_id":"kb","content":"x","doc_type":"pdf","image_id":"img"}]},[]]`)}
		in := []map[string]any{{"role": "user", "id": "old"}, {"role": "assistant", "content": "answer"}, {"role": "user", "id": "new"}}
		withPrologue, err := svc.buildSessionMessages(session, in)
		if err != nil || len(withPrologue) != 4 || withPrologue[0]["content"] != "hello" {
			t.Fatal(withPrologue, err)
		}
		once, err := svc.buildSessionMessages(session, withPrologue)
		if err != nil || len(once) != 4 {
			t.Fatal(once, err)
		}
		replay, err := completionMessages(session, in[:1])
		if err != nil || len(replay) != 2 || replay[0]["content"] != "hello" {
			t.Fatal(replay, err)
		}
		payload, err := buildSessionPayload(session, nil)
		if err != nil || len(payload.Reference) != 2 {
			t.Fatal(payload, err)
		}
		chunks := payload.Reference[0].(map[string]any)["chunks"].([]map[string]any)
		if len(chunks) != 1 || chunks[0]["id"] != "a" || chunks[0]["doc_type"] != "pdf" || chunks[0]["dataset_id"] != "kb" || chunks[0]["image_id"] != "img" {
			t.Fatal(chunks)
		}
	}
	if _, err := parseMessages(json.RawMessage(`{"invalid":[]}`)); err == nil {
		t.Fatal("invalid history accepted")
	}
}

func TestChatSessionUploadOwnershipScratch(t *testing.T) {
	t.Setenv("MAX_FILE_NUM_PER_USER", "")
	f := scratch.New(t)
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { factory.SetStorage(previous) })
	actor := f.Prefix
	infos, err := NewFileService().UploadInfos(t.Context(), actor, agentUploadFileHeaders(t, "owned attachment"))
	if err != nil || len(infos) != 1 {
		t.Fatal(infos, err)
	}
	f.ReadObject(t, actor+"-downloads", infos[0].ID, []byte("owned attachment"))
	raw, err := json.Marshal(infos)
	if err != nil {
		t.Fatal(err)
	}
	var descriptors []any
	if err := json.Unmarshal(raw, &descriptors); err != nil {
		t.Fatal(err)
	}
	messages := []map[string]any{{"role": "user", "content": "question", "files": descriptors}}
	dialog := &entity.Chat{TenantID: actor, PromptConfig: entity.JSONMap{"system": "Use {knowledge}"}}
	svc := ChatPipelineService{}
	if _, err := svc.completionKnowledge(t.Context(), "foreign", dialog, messages, nil, nil); !errors.Is(err, ErrAgentFileUnavailable) {
		t.Fatal("foreign attachment accepted", err)
	}
	got, err := svc.completionKnowledge(t.Context(), actor, dialog, messages, map[string]any{"knowledge": "external"}, nil)
	if err != nil || len(got.history) != 2 || !strings.Contains(got.history[0].Content.(string), "Use external\nowned attachment") {
		t.Fatal(got, err)
	}
	if dialog.PromptConfig["system"] != "Use {knowledge}" {
		t.Fatal("attachment persisted on dialog")
	}
	f.Journal.Event("chat-upload-readback", map[string]any{"actor": actor, "attachment": infos[0].ID, "foreign_rejected": true})
}
