package service

import (
	"context"
	"testing"

	"multirag/internal/ingestion/pipeline"
)

func TestCancelledProgressDoesNotEnterStorage(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	sink := newProgressSink(nil, "attempt")
	sink.OnComponentTotal(ctx, "task", 3)
	sink.OnComponentProgress(ctx, pipeline.ProgressEvent{TaskID: "task", DocumentID: "doc"})
	if sink.total != 0 {
		t.Fatal("a cancelled callback changed the denominator")
	}
}
