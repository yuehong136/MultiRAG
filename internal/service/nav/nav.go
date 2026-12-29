// Package nav shares the dataset navigation contract without introducing a
// dependency between ingestion, agent tools and the search implementation.
package nav

import (
	"context"
	"errors"
	"sync"
)

const (
	TypeNavDoc       = "nav_doc"
	TypeNavCluster   = "nav_cluster"
	MatchKindDoc     = "doc"
	MatchKindChapter = "chapter"
	MatchKindBoth    = "both"
)

var ErrUnavailable = errors.New("dataset navigation unavailable")

type NavNode struct {
	Name            string   `json:"name"`
	Description     string   `json:"description"`
	DocCount        int      `json:"doc_count"`
	Type            string   `json:"type"`
	DocID           string   `json:"doc_id,omitempty"`
	HasChildren     bool     `json:"has_children"`
	Parent          string   `json:"parent_kwd,omitempty"`
	Matched         bool     `json:"matched,omitempty"`
	MatchKind       string   `json:"match_kind,omitempty"`
	MatchedChapters []string `json:"matched_chapters,omitempty"`
}

type NavHit struct {
	Type   string
	DocID  string
	DocIDs []string
	Name   string
	Score  float64
}

type UpsertDocInput struct {
	TenantID, DatasetID, DocID string
	CompileKind, Summary       string
	TemplateIDs                []string
	Embedding                  []float32
}

type NavService interface {
	// A nil scope means all authorized documents. A non-nil empty scope means none.
	Search(ctx context.Context, tenantID, kbID, query string, embedding []float32, docScope []string, topK int) ([]NavHit, error)
	ListClusters(ctx context.Context, tenantID, kbID, keywords string, page, pageSize int) ([]NavNode, int64, error)
	ListChildren(ctx context.Context, tenantID, kbID, name, keywords string, page, pageSize int) ([]NavNode, int64, error)
}

// Projector builds an update from a complete authorized snapshot. The returned
// function only mutates and verifies the index. Call it inside the publication
// fence so an expired writer can never commit an earlier revision.
type Projector interface {
	PrepareNavigation(ctx context.Context, tenantID, datasetID string, revision int64, docs []UpsertDocInput) (apply func(context.Context) error, err error)
}

var services struct {
	sync.RWMutex
	current NavService
}

func SetNavService(s NavService) {
	services.Lock()
	defer services.Unlock()
	services.current = s
}

func GetNavService() NavService {
	services.RLock()
	defer services.RUnlock()
	return services.current
}
