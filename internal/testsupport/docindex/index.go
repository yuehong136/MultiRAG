package docindex

import (
	"context"
	"encoding/json"
	"errors"
	"sort"
	"strings"
	"sync"

	"multirag/internal/engine"
	"multirag/internal/engine/types"
)

// Only storage/index acknowledgements are controlled here. SQL row locks,
// transactions, Redis nonces/Lua and independent SQL/Redis readback are real.
type Index struct {
	SourceIDs func(any) ([]string, error)
	engine.DocEngine
	mu                         sync.Mutex
	Datasets                   map[string]bool
	Rows                       map[string]map[string]any
	Metadata                   map[string]string
	FailDelete                 bool
	ExpectedBase               map[string]string
	PauseEntered, PauseRelease chan struct{}
	pauseOnce                  sync.Once
	LoseGraphUpdate            bool
}

func (s *Index) ChunkStoreExists(ctx context.Context, base string, kb string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if expected, ok := s.ExpectedBase[kb]; ok && expected != base {
		return false, errors.New("wrong backend index base")
	}
	return s.Datasets[kb], nil
}

func (s *Index) MetadataStoreExists(ctx context.Context, _ string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	return true, nil
}

func deleteLiveMatches(value string, selection any) bool {
	switch values := selection.(type) {
	case string:
		return value == values
	case []string:
		for _, candidate := range values {
			if value == candidate {
				return true
			}
		}
	}
	return false
}

func (s *Index) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	rows := []map[string]any{}
	if len(req.IndexNames) == 1 && strings.HasPrefix(req.IndexNames[0], "multirag_doc_meta_") {
		for id, kb := range s.Metadata {
			if len(req.KbIDs) == 1 && req.KbIDs[0] == kb && deleteLiveMatches(id, req.Filter["id"]) {
				rows = append(rows, map[string]any{"id": id, "kb_id": kb})
			}
		}
		return &types.SearchResult{Chunks: rows[:min(len(rows), req.Limit)], Total: int64(len(rows))}, nil
	}
	if len(req.KbIDs) == 1 {
		if expected, ok := s.ExpectedBase[req.KbIDs[0]]; ok && (len(req.IndexNames) != 1 || req.IndexNames[0] != expected) {
			return nil, errors.New("wrong search index base")
		}
	}
	for _, row := range s.Rows {
		kb, _ := row["kb_id"].(string)
		if len(req.KbIDs) != 1 || req.KbIDs[0] != kb {
			continue
		}
		matches := true
		for key, value := range req.Filter {
			text, _ := row[key].(string)
			if !deleteLiveMatches(text, value) {
				matches = false
			}
		}
		if matches {
			copy := map[string]any{}
			for _, key := range req.SelectFields {
				if value, ok := row[key]; ok {
					copy[key] = value
				}
			}
			rows = append(rows, copy)
		}
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i]["id"].(string) < rows[j]["id"].(string) })
	total := int64(len(rows))
	start := min(req.Offset, len(rows))
	end := min(start+req.Limit, len(rows))
	return &types.SearchResult{Chunks: rows[start:end], Total: total}, nil
}

func (s *Index) DeleteChunks(ctx context.Context, condition map[string]any, _ string, kb string) (int64, error) {
	if err := ctx.Err(); err != nil {
		return 0, err
	}
	if s.PauseEntered != nil {
		s.pauseOnce.Do(func() { close(s.PauseEntered); <-s.PauseRelease })
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.FailDelete {
		return 0, errors.New("controlled index failure")
	}
	var count int64
	for id, row := range s.Rows {
		matches := row["kb_id"] == kb
		for key, value := range condition {
			text, _ := row[key].(string)
			if !deleteLiveMatches(text, value) {
				matches = false
			}
		}
		if matches {
			delete(s.Rows, id)
			count++
		}
	}
	return count, nil
}

func (s *Index) UpdateChunks(ctx context.Context, condition, values map[string]any, _ string, kb string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, row := range s.Rows {
		matches := row["kb_id"] == kb
		for key, value := range condition {
			text, _ := row[key].(string)
			if !deleteLiveMatches(text, value) {
				matches = false
			}
		}
		if !matches {
			continue
		}
		for key, value := range values {
			if key == "remove" {
				for field, remove := range value.(map[string]any) {
					if s.SourceIDs == nil {
						return errors.New("missing graph source decoder")
					}
					sources, err := s.SourceIDs(row[field])
					if err != nil {
						return err
					}
					kept := []string{}
					for _, source := range sources {
						if source != remove {
							kept = append(kept, source)
						}
					}
					row[field] = kept
				}
			} else {
				row[key] = value
			}
		}
	}
	if _, removing := values["remove"]; removing && s.LoseGraphUpdate {
		s.LoseGraphUpdate = false
		return errors.New("controlled lost graph update acknowledgement")
	}
	return nil
}

func (s *Index) DeleteMetadata(ctx context.Context, condition map[string]any, _ string) (int64, error) {
	if err := ctx.Err(); err != nil {
		return 0, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var count int64
	for id, kb := range s.Metadata {
		if condition["kb_id"] == kb && deleteLiveMatches(id, condition["id"]) {
			delete(s.Metadata, id)
			count++
		}
	}
	return count, nil
}

// Snapshot captures the controlled stores under one lock for independent readback.
func (s *Index) Snapshot() ([]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return json.Marshal([]any{s.Datasets, s.Rows, s.Metadata})
}
