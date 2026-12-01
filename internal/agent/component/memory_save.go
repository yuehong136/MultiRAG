package component

import (
	"context"
	"errors"
)

// ErrMemoryServiceMissing indicates that the run has no authorized memory writer.
var ErrMemoryServiceMissing = errors.New("memory persistence is unavailable")

type MemorySaveRequest struct {
	MemoryIDs     []string
	UserID        string
	AgentID       string
	SessionID     string
	UserInput     string
	AgentResponse string
}

type MemorySaver interface {
	Save(context.Context, MemorySaveRequest) error
}

type memorySaverKey struct{}

// WithMemorySaver supplies the memory writer authorized for the current run.
func WithMemorySaver(ctx context.Context, saver MemorySaver) context.Context {
	return context.WithValue(ctx, memorySaverKey{}, saver)
}

func saveMemory(ctx context.Context, req MemorySaveRequest) error {
	saver, _ := ctx.Value(memorySaverKey{}).(MemorySaver)
	if saver == nil {
		return ErrMemoryServiceMissing
	}
	return saver.Save(ctx, req)
}
