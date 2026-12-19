//go:build integration

package service

import (
	"context"
	"testing"
	"time"
)

func TestAgentbotExecutionScratch(t *testing.T) {
	f := newAgentExecutionFixture(t)
	a := f.service()
	canvas := f.create(t, a, f.owner, agentMessageDSL("Echo {{sys.query}}"), "me")
	bot := NewBotService(a, nil)
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	for _, test := range []struct{ actor, session string }{{f.team, ""}, {f.owner, agentTestID()}} {
		if _, _, err := bot.AgentbotCompletion(ctx, test.actor, canvas.ID, AgentbotCompletionRequest{SessionID: test.session, Question: "blocked"}); err == nil {
			t.Fatal("unauthorized or missing session accepted")
		}
	}
	var session string
	for _, q := range []string{"first", "follow up"} {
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
		if got, err := f.redisRead.Get(ctx, agentSessionKey(f.owner, canvas.ID, session)).Result(); err != nil || got != run || f.record(t, run).Status != "succeeded" {
			t.Fatalf("session or run not persisted: %v", err)
		}
	}
}
