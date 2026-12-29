//go:build integration

package service

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"multirag/internal/entity"
	"multirag/internal/storage"
)

func TestAgentbotExecutionScratch(t *testing.T) {
	f := newAgentExecutionFixture(t)
	f.journal.Event("reserve-agentbot-chat-table", map[string]any{"table": "usr_ai.t_ai_api4conversations"})
	if err := f.db.AutoMigrate(&entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	a := f.service()
	canvas := f.create(t, a, f.owner, agentMessageDSL("Echo {{sys.query}}"), "me")
	bot := NewBotService(a, nil)
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	for _, test := range []struct{ actor, session string }{{f.team, ""}, {f.owner, agentTestID()}} {
		if _, _, err := bot.AgentbotCompletion(ctx, test.actor, canvas.ID, AgentbotCompletionRequest{SessionID: test.session, Question: "blocked"}); err == nil {
			t.Fatal("unauthorized or missing session accepted")
		} else if test.actor != f.owner && err.Error() != "Agent not found or no permission." {
			t.Fatalf("unexpected denial: %v", err)
		}
	}
	var session string
	for i, q := range []string{"first", "follow up"} {
		run := f.reserveRun(t, a)
		events, code, err := bot.AgentbotCompletion(ctx, f.owner, canvas.ID, AgentbotCompletionRequest{SessionID: session, Question: q})
		assertAgentSuccess(t, code, err)
		all := collectAgentIntegrationEvents(t, ctx, events)
		for _, ev := range all {
			if ev.SessionID != "" && session == "" {
				session = ev.SessionID
				key := agentSessionKey(f.owner, canvas.ID, session)
				f.keys = append(f.keys, key)
				f.journal.Event("agentbot-session", map[string]any{"key": key})
			}
		}
		message := agentEvent(t, all, "message")
		if session == "" || message.SessionID != session || message.RunID != run || message.Data["content"] != "Echo "+q {
			t.Fatalf("unexpected message: %+v", message)
		}
		agentEvent(t, all, "workflow_finished")
		var turns, messages int
		var last string
		err = f.read.QueryRowContext(ctx, `SELECT (dsl#>>'{globals,sys.conversation_turns}')::int,jsonb_array_length(message),message->(-1)->>'content' FROM t_ai_api4conversations WHERE id=$1 AND dialog_id=$2 AND user_id=$3 AND source='agent'`, session, canvas.ID, f.owner).Scan(&turns, &messages, &last)
		if err != nil || turns != i+1 || messages != turns*2 || last != "Echo "+q {
			t.Fatal(turns, messages, last, err)
		}
		if got, err := f.redisRead.Get(ctx, agentSessionKey(f.owner, canvas.ID, session)).Result(); err != nil || got != run || f.record(t, run).Status != "succeeded" {
			t.Fatalf("session or run not persisted: %v", err)
		}
	}
}

func TestAgentbotAttachmentAndPauseScratch(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	ctx := t.Context()
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	factory.SetStorage(newMemoryAgentUploadStore())
	t.Cleanup(func() { factory.SetStorage(old) })
	t.Setenv("MAX_FILE_NUM_PER_USER", "")
	row := f.create(t, s, f.owner, json.RawMessage(`{"components":{
 "begin":{"obj":{"component_name":"Begin","params":{"layout_recognize":"Plain Text"}},"upstream":[],"downstream":["early"]},
 "early":{"obj":{"component_name":"Message","params":{"text":"{{sys.files}}"}},"upstream":["begin"],"downstream":["wait"]},
 "wait":{"obj":{"component_name":"UserFillUp","params":{"inputs":{"approval":{"type":"text"}},"tips":"Enter reply"}},"upstream":["early"],"downstream":["final"]},
 "final":{"obj":{"component_name":"Message","params":{"text":"Accepted {{wait@approval}}"}},"upstream":["wait"],"downstream":[]}}}`), "me")
	f.journal.Event("reserve-agentbot-attachment-table", map[string]any{"table": "usr_ai.t_ai_api4conversations"})
	if err := f.db.AutoMigrate(&entity.API4Conversation{}); err != nil {
		t.Fatal(err)
	}
	headers := agentUploadFileHeaders(t, string(agentAttachmentPDF("Attachment")))
	headers[0].Filename = "bot.pdf"
	headers[0].Header.Set("Content-Type", "application/pdf")
	raw, code, err := s.UploadFiles(ctx, f.owner, row.ID, headers)
	assertAgentSuccess(t, code, err)
	d := raw.(AgentUploadDescriptor)
	files := []map[string]any{{"id": d.ID, "created_by": d.CreatedBy, "mime_type": d.MIMEType, "name": d.Name, "created_at": d.CreatedAt}}
	bot := NewBotService(s, nil)
	run := f.reserveRun(t, s)
	stream, code, err := bot.AgentbotCompletion(ctx, f.owner, row.ID, AgentbotCompletionRequest{Query: "read", Files: files, Shared: true, Stream: true})
	assertAgentSuccess(t, code, err)
	events := collectAgentIntegrationEvents(t, ctx, stream)
	sid := agentEvent(t, events, "waiting_for_user").SessionID
	key := agentSessionKey(f.owner, row.ID, sid)
	f.journal.Event("agentbot-attachment-owned-key", map[string]any{"key": key})
	f.keys = append(f.keys, key)
	if sid == "" || events[len(events)-2].Event != "message_end" || !strings.Contains(AgentMessageText(agentEvent(t, events, "message").Data), "Attachment") {
		t.Fatal("attachment did not reach the form")
	}
	if _, _, err := bot.AgentbotCompletion(ctx, f.owner, row.ID, AgentbotCompletionRequest{SessionID: sid, Files: files, Query: "replace", Shared: true}); err == nil {
		t.Fatal("resume replaced the upload")
	}
	stream, code, err = bot.AgentbotCompletion(ctx, f.owner, row.ID, AgentbotCompletionRequest{SessionID: sid, Query: "approved", Shared: true, Stream: true})
	assertAgentSuccess(t, code, err)
	events = collectAgentIntegrationEvents(t, ctx, stream)
	final := agentEvent(t, events, "workflow_finished")
	if final.RunID != run || final.Data["outputs"] != "Accepted approved" {
		t.Fatal("changed or replayed the form", final.Data["outputs"])
	}
	var ok bool
	err = f.read.QueryRowContext(ctx, `SELECT jsonb_array_length(message)=4 AND message#>>'{1,runtime_pause,answer_completed}'='true'
 AND message#>>'{3,content}'='Accepted approved' AND dsl#>'{globals,sys.files}'='[]'::jsonb
 FROM t_ai_api4conversations WHERE id=$1 AND user_id=$2 AND dialog_id=$3 AND source='agent'`, sid, f.owner, row.ID).Scan(&ok)
	if err != nil || !ok {
		t.Fatal("bot session not committed", err)
	}
}
