package tool

import (
	"context"
	"github.com/cloudwego/eino/schema"

	"multirag/internal/agent/chat"
	"multirag/internal/agenticrag"
)

func (t *sourceTool) structured() bool {
	return t.method == agenticrag.Tree || t.method == agenticrag.Ontology || t.method == agenticrag.Mindmap
}
func (t *sourceTool) selector(r canvasReader) agenticrag.Complete {
	var selectCandidates agenticrag.Complete
	if t.model != "" {
		selectCandidates = func(ctx context.Context, system, data string) (string, error) {
			return chat.Complete(ctx, r.db, t.model, []schema.Message{{Role: schema.System, Content: system}, {Role: schema.User, Content: data}}, 256)
		}
	}
	return selectCandidates
}

func (t *sourceTool) navigate(ctx context.Context, r canvasReader, scopes []agenticrag.Scope, topic string) ([]agenticrag.Scope, error) {
	return agenticrag.RouteDocuments(ctx, r.db, r.actor, scopes, topic, t.top, t.selector(r))
}
