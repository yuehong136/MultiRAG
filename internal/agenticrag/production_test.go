package agenticrag

import (
	"context"
	"errors"
	"testing"
)

func TestResearchDirectAndCancellation(t *testing.T) {
	req := Request{Question: "direct", Depth: 1, Lookup: func(ctx context.Context, c Claim) ([]Passage, error) {
		if c.Method != Hybrid || c.Query != "direct" {
			t.Error(c)
		}
		return []Passage{samplePassage("kb", "a")}, nil
	}}
	out, err := Research(t.Context(), req)
	if err != nil || out.Status != Sufficient || out.Rounds != 1 {
		t.Fatal(out, err)
	}
	blocked := errors.New("stream closed")
	req.Progress = func(string) error { return blocked }
	if _, err = Research(t.Context(), req); !errors.Is(err, blocked) {
		t.Fatal(err)
	}
	req.Progress = nil
	child, cancel := context.WithCancel(t.Context())
	defer cancel()
	waiting := make(chan struct{})
	finished := make(chan error, 1)
	go func(copy Request) {
		copy.Lookup = func(ctx context.Context, _ Claim) ([]Passage, error) {
			close(waiting)
			<-ctx.Done()
			return nil, ctx.Err()
		}
		_, err := Research(child, copy)
		finished <- err
	}(req)
	<-waiting
	out, err = Research(t.Context(), req)
	cancel()
	if err != nil || out.Status != Sufficient || !errors.Is(<-finished, context.Canceled) {
		t.Fatal(err, out)
	}
	req.Lookup = func(context.Context, Claim) ([]Passage, error) { return nil, nil }
	if out, err = Research(t.Context(), req); err != nil || out.Status != Insufficient || len(out.Passages) != 0 {
		t.Fatal(out, err)
	}
	req.Lookup = func(context.Context, Claim) ([]Passage, error) { return nil, context.DeadlineExceeded }
	if _, err = Research(t.Context(), req); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
}
