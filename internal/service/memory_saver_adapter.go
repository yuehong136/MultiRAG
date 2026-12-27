package service

import (
	"context"
	"errors"

	"multirag/internal/agent/component"
)

// NewAgentServiceWithMemory uses the same memory store and queue as the API.
func NewAgentServiceWithMemory(memories *MemoryService) *AgentService {
	agents := NewAgentService()
	agents.memoryService = memories
	return agents
}

// Each run owns its authorization and session binding, including on resume.
// A node can choose destinations but cannot impersonate another caller.
type agentMemorySaver struct {
	memories  *MemoryService
	actorID   string
	canvasID  string
	sessionID string
}

func (s agentMemorySaver) Save(ctx context.Context, req component.MemorySaveRequest) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if s.actorID == "" || s.canvasID == "" || s.sessionID == "" {
		return component.ErrMemoryServiceMissing
	}
	if s.memories == nil {
		s.memories = NewMemoryService()
	}
	ok, _, err := s.memories.AddMessage(ctx, s.actorID, req.MemoryIDs, MemoryMessage{
		UserID: s.actorID, AgentID: s.canvasID, SessionID: s.sessionID,
		UserInput: req.UserInput, AgentResponse: req.AgentResponse,
	})
	if err != nil {
		return err
	}
	if !ok {
		return errors.New("memory write declined")
	}
	return nil
}
