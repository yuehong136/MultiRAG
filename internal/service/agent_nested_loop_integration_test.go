//go:build integration

package service

import (
	"bytes"
	"encoding/json"
	"testing"

	"github.com/redis/go-redis/v9"
	"multirag/internal/common"
)

func TestAgentExecutionIntegrationNestedLoopResume(t *testing.T) {
	f := newAgentExecutionFixture(t)
	initial := f.service()
	graph := json.RawMessage(`{
		"version":1,
		"components":{
			"begin":{"obj":{"component_name":"Begin","params":{"inputs":{"topic":{"type":"line"}}}},"upstream":[],"downstream":["loop"]},
			"loop":{"obj":{"component_name":"Loop","params":{
				"maximum_loop_count":2,
				"loop_variables":[{"variable":"counter","input_mode":"constant","value":0,"type":"number"}],
				"loop_termination_condition":[{"variable":"ask@user_input","operator":"is","value":"finish","input_mode":"constant"}]
			}},"upstream":["begin"],"downstream":["increment"]},
			"increment":{"obj":{"component_name":"VariableAssigner","params":{
				"variables":[{"variable":"loop@counter","operator":"+=","parameter":1,"input_mode":"constant"}]
			}},"upstream":["loop"],"downstream":["ask"]},
			"ask":{"obj":{"component_name":"UserFillUp","params":{"tips":"Please reply to {{begin@topic}}","inputs":{"answer":{"type":"line"}}}},"upstream":["increment"],"downstream":["message"]},
			"message":{"obj":{"component_name":"Message","params":{"text":"{{begin@query}} / {{loop@counter}} / {{ask@user_input}}"}},"upstream":["ask"],"downstream":[]}
		}
	}`)
	row := f.create(t, initial, f.owner, graph, "team")
	otherCanvas := f.create(t, initial, f.owner, agentMessageDSL("wrong canvas"), "me")
	runID := f.reserveRun(t, initial)

	pause := func(events []AgentRunEvent, want string) string {
		text := ""
		ends := 0
		t.Helper()
		for _, event := range events {
			if event.Event == "message" {
				text += AgentMessageText(event.Data)
			}
			if event.Event == "message_end" {
				ends++
			}
			if event.RunID != runID || event.Event == "workflow_finished" {
				t.Fatalf("unexpected event before resume: %v", event)
			}
		}
		if text != want || want == "" && ends != 0 || want != "" && ends != 1 || events[len(events)-1].Event != "waiting_for_user" {
			t.Fatalf("partial message %q ends %d; events=%+v", text, ends, events)
		}
		event := agentEvent(t, events, "waiting_for_user")
		spec, _ := event.Data["input_spec"].(map[string]any)
		if spec["tips"] != "Please reply to original" || spec["component_id"] != "ask" {
			t.Fatalf("expected a fresh wait after the starter field: %#v", spec)
		}
		id, _ := event.Data["interrupt_id"].(string)
		record := f.record(t, runID)
		if id == "" || record.Status != "waiting" || record.ActorID != f.owner ||
			record.CanvasID != row.ID || record.TenantID != f.owner || len(record.InterruptIDs) != 1 || record.InterruptIDs[0] != id {
			t.Fatalf("wait did not durably bind run and interrupt identities: %v", event)
		}
		return id
	}
	firstID := pause(f.run(t, initial, f.owner, row.ID, &AgentRunRequest{Query: "original"}), "")
	snapshot := f.record(t, runID).DSL
	checkpointKey := "agent:cp:" + runID
	readCheckpoint := func() []byte {
		t.Helper()
		checkpoint, err := f.redisRead.Get(t.Context(), checkpointKey).Bytes()
		if err != nil || len(checkpoint) == 0 {
			t.Fatalf("Loop checkpoint unavailable: %v", err)
		}
		return checkpoint
	}
	firstCheckpoint := readCheckpoint()

	// Rebuild the service and use an independent Redis client for both resumes.
	options := *f.redis.Options()
	client := redis.NewClient(&options)
	t.Cleanup(func() { _ = client.Close() })
	resumed := f.service()
	resumed.runClient = func() (*redis.Client, error) { return client, nil }
	for _, attempt := range []struct {
		actor, canvas, interrupt string
		code                     common.ErrorCode
	}{
		{f.team, row.ID, firstID, common.CodeNotFound},
		{f.owner, otherCanvas.ID, firstID, common.CodeNotFound},
		{f.owner, row.ID, "unknown-interrupt", common.CodeConflict},
	} {
		events, code, err := resumed.RunAgent(t.Context(), attempt.actor, attempt.canvas, &AgentRunRequest{
			RunID: runID, InterruptID: attempt.interrupt, Resume: "unauthorized",
		})
		if events != nil || code != attempt.code || err == nil {
			t.Fatalf("invalid resume entered Loop: %v %v", code, err)
		}
	}
	if !bytes.Equal(readCheckpoint(), firstCheckpoint) {
		t.Fatal("denied resumes modified the checkpoint")
	}

	_, code, err := resumed.UpdateAgent(t.Context(), f.owner, row.ID, &SaveAgentRequest{DSL: agentMessageDSL("edited draft")})
	assertAgentSuccess(t, code, err)
	secondID := pause(f.run(t, resumed, f.owner, row.ID, &AgentRunRequest{
		RunID: runID, InterruptID: firstID, Resume: "continue",
	}), "original / 1 / continue")
	if secondID == firstID || bytes.Equal(readCheckpoint(), firstCheckpoint) {
		t.Fatal("second iteration did not persist a distinct wait")
	}
	stream, code, err := resumed.RunAgent(t.Context(), f.owner, row.ID, &AgentRunRequest{RunID: runID, InterruptID: firstID, Resume: "stale"})
	if stream != nil || code != common.CodeConflict || err == nil {
		t.Fatal("consumed interrupt ID was accepted during the second wait")
	}
	events := f.run(t, resumed, f.owner, row.ID, &AgentRunRequest{RunID: runID, InterruptID: secondID, Resume: "finish"})
	message := agentEvent(t, events, "message")
	if message.RunID != runID || message.Data["content"] != "original / 2 / finish" {
		t.Fatalf("lost prior checkpoint state or replayed a completed iteration: %v", message)
	}
	if answer := agentEvent(t, events, "workflow_finished").Data["outputs"]; answer != "original / 2 / finish" {
		t.Fatal("duplicated loop reply", answer)
	}
	record := f.record(t, runID)
	if record.Status != "succeeded" || !bytes.Equal(record.DSL, snapshot) || len(record.InterruptIDs) != 0 || f.modelCalls.Load() != 0 {
		t.Fatal("terminal state does not reflect the immutable model-free run")
	}
	if present, err := f.redisRead.Exists(t.Context(), checkpointKey, agentRecordKey(runID)+":lock", agentRecordKey(runID)+":cancel").Result(); err != nil || present != 0 {
		t.Fatal("terminal Loop run retained checkpoint, lease or cancel keys")
	}
	f.journal.Event("nested-loop-redis-readback", map[string]any{"run_id": runID, "canvas_id": row.ID, "distinct_interrupts": true, "cross_actor_canvas_and_stale_denied": true, "immutable_draft": true, "prior_state": "original / 2 / finish", "terminal_keys_absent": true})
}
