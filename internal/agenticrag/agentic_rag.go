package agenticrag

import (
	"context"
	"errors"
	"maps"
	"strings"
)

type Passage struct {
	Revision                            int64
	Tenant, Dataset, Document, ID, Text string
	Data                                map[string]any
}
type Request struct {
	Question, Query string
	History         []string
	Depth           int
	Complete        Complete
	Lookup          func(context.Context, Claim) ([]Passage, error)
	// Web receives only the original public question. Neither previous turns
	// nor retrieved passages enter the external request.
	Web      func(context.Context, string) ([]Passage, error)
	Progress func(string) error
}

type Status string

const (
	Sufficient   Status = "sufficient"
	Partial      Status = "partial"
	Insufficient Status = "insufficient"
	Conflict     Status = "conflict"
)

type Result struct {
	Status   Status
	Passages []Passage
	Missing  []string
	Rounds   int
}
type sourceKey struct{ tenant, kb, doc, id string }
type run struct {
	Request
	Result
	mode  Mode
	index map[sourceKey]int
	cache map[string][]Passage
}

func (r *run) emit(message string) error {
	if r.Progress == nil {
		return nil
	}
	return r.Progress(message)
}
func (r *run) merge(rows []Passage) {
	for _, row := range rows {
		if row.ID == "" || row.Document == "" || strings.TrimSpace(row.Text) == "" {
			continue
		}
		key := sourceKey{row.Tenant, row.Dataset, row.Document, row.ID}
		if _, ok := r.index[key]; ok {
			continue
		}
		row.Data = maps.Clone(row.Data)
		r.index[key] = len(r.Passages)
		r.Passages = append(r.Passages, row)
	}
}

func (r *run) excerpts() []string {
	limit := min(24, len(r.Passages))
	texts := make([]string, 0, limit)
	for _, row := range r.Passages[:limit] {
		snippet := []rune(Preview(row.Text, nil))
		texts = append(texts, string(snippet[:min(len(snippet), 480)]))
	}
	return texts
}

// Research owns all caches, budgets and progress output for one turn.
// Answer generation remains exclusively with the chat pipeline.
func Research(ctx context.Context, request Request) (Result, error) {
	if err := ctx.Err(); err != nil {
		return Result{}, err
	}
	mode, err := ModeFor(request.Depth)
	if err != nil {
		return Result{}, err
	}
	if request.Lookup == nil || strings.TrimSpace(request.Question) == "" {
		return Result{}, errors.New("invalid research request")
	}
	if request.Query == "" {
		request.Query = request.Question
	}
	r := run{Request: request, mode: mode, index: map[sourceKey]int{}, cache: map[string][]Passage{}, Result: Result{Status: Insufficient}}
	if err = r.emit("[Agentic RAG] Searching sources."); err != nil {
		return Result{}, err
	}
	work, cancel := context.WithTimeout(ctx, mode.Timeout)
	defer cancel()
	err = r.orchestrate(work)
	if ctx.Err() != nil {
		return Result{}, ctx.Err()
	}
	if err != nil {
		if !errors.Is(err, context.DeadlineExceeded) || work.Err() != context.DeadlineExceeded || len(r.Passages) == 0 {
			return Result{}, err
		}
		r.Status = Partial
	}
	finish := "No matching passages found."
	if len(r.Passages) > 0 {
		finish = "Some questions remain unresolved."
		if r.Status == Sufficient {
			finish = "Evidence checked."
		}
	}
	if err := r.emit("[Composing the answer] " + finish); err != nil {
		return Result{}, err
	}
	return r.Result, ctx.Err()
}
