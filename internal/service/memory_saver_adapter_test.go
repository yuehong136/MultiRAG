package service

import (
	"context"
	"errors"
	"testing"

	"multirag/internal/agent/component"
)

func TestAgentMemoryRequiresAuthorizedSession(t *testing.T) {
	req := component.MemorySaveRequest{MemoryIDs: []string{"bank"}, UserID: "untrusted", UserInput: "query", AgentResponse: "answer"}
	for _, s := range []agentMemorySaver{
		{canvasID: "a", sessionID: "s"},
		{actorID: "u", sessionID: "s"},
		{actorID: "u", canvasID: "a"},
	} {
		if err := s.Save(t.Context(), req); !errors.Is(err, component.ErrMemoryServiceMissing) {
			t.Fatal(err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	s := agentMemorySaver{actorID: "u", canvasID: "a", sessionID: "s"}
	if err := s.Save(ctx, req); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
