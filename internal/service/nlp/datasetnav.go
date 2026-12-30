package nlp

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"reflect"
	"slices"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/service/nav"
)

const (
	navRoot      = "root"
	navKind      = "dataset_nav"
	navReadLimit = 10000
)

var errNavigationChanged = errors.New("dataset navigation changed during read")

type NavModels interface {
	Embed(ctx context.Context, kb *entity.Knowledgebase, text string, query bool) ([]float32, error)
	Summarize(ctx context.Context, tenant *entity.Tenant, texts []string) (name, summary string, err error)
}

type NavService struct {
	db     *gorm.DB
	store  engine.DocEngine
	models NavModels
}

func NewNavService(db *gorm.DB, store engine.DocEngine, models NavModels) *NavService {
	return &NavService{db: db, store: store, models: models}
}

type navSnapshot struct {
	kb       entity.Knowledgebase
	tenant   entity.Tenant
	base     string
	revision int64
	names    map[string]string
}

// snapshot fences both sides of a physical read. An unconfirmed navigation
// pass is never a usable source, even if some new rows have reached the index.
func (s *NavService) snapshot(ctx context.Context, tenant, dataset string, writing int64) (navSnapshot, error) {
	var snap navSnapshot
	if s == nil || s.db == nil || s.store == nil || tenant == "" || dataset == "" {
		return snap, nav.ErrUnavailable
	}
	db := s.db.WithContext(ctx)
	if err := db.Select("id,tenant_id,name,embd_id,tenant_embd_id").Where("tenant_id=? AND id=? AND status=?", tenant, dataset, "1").Take(&snap.kb).Error; err != nil {
		return snap, err
	}
	if err := db.Select("id,llm_id,tenant_llm_id,embd_id,tenant_embd_id").Where("id=? AND status=?", tenant, "1").Take(&snap.tenant).Error; err != nil {
		return snap, err
	}
	snap.base = "multirag_" + tenant
	if engine.Type(s.store) == engine.EngineInfinity {
		snap.base += "_" + snap.kb.Name
	}
	var job entity.KnowledgeCompileJob
	err := db.Select("revision,applied,pending_revision,nav_applied").Where("tenant_id=? AND dataset_id=?", tenant, dataset).Take(&job).Error
	if errors.Is(err, gorm.ErrRecordNotFound) && writing == 0 {
		return snap, nil
	}
	if err != nil {
		return snap, err
	}
	if job.PendingRevision != 0 || job.Revision != job.Applied || job.Applied <= 0 ||
		(writing == 0 && job.NavApplied != job.Applied) || (writing != 0 && (job.Revision != writing || job.NavApplied >= writing)) {
		return snap, errNavigationChanged
	}
	snap.revision = job.Revision
	var docs []struct{ ID, Name string }
	err = db.Table("t_ai_documents d").Select("d.id,d.name").Joins("JOIN knowledge_compile_docs c ON c.doc_id=d.id AND c.dataset_id=d.kb_id").
		Where("c.tenant_id=? AND c.dataset_id=? AND d.status=? AND c.revision<=?", tenant, dataset, "1", job.Revision).Scan(&docs).Error
	if err != nil {
		return snap, err
	}
	snap.names = make(map[string]string, len(docs))
	for _, d := range docs {
		snap.names[d.ID] = d.Name
	}
	return snap, nil
}

func (s *NavService) validateRead(ctx context.Context, snap navSnapshot) error {
	latest, err := s.snapshot(ctx, snap.tenant.ID, snap.kb.ID, 0)
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(snap, latest) {
		return errNavigationChanged
	}
	return nil
}

// The in-index payload is shared by ES and Infinity. It retains the normalized
// centroid even on engines that omit dense vector columns from source reads.
type navRecord struct {
	Type        string    `json:"type"`
	Name        string    `json:"name"`
	Description string    `json:"description"`
	Parent      string    `json:"parent"`
	Depth       int       `json:"depth"`
	DocID       string    `json:"doc_id,omitempty"`
	Members     []string  `json:"members,omitempty"`
	TemplateIDs []string  `json:"templates,omitempty"`
	Source      string    `json:"source"`
	Vector      []float32 `json:"centroid"`
}

type navTree map[string]navRecord

func navID(keys ...string) string {
	raw, _ := json.Marshal(keys)
	return fmt.Sprintf("%x", sha256.Sum256(raw))
}

func navUnit(vector []float32, dim int) ([]float32, error) {
	var norm float64
	for _, v := range vector {
		norm += float64(v) * float64(v)
	}
	if norm <= 0 || math.IsNaN(norm) || math.IsInf(norm, 0) || dim > 0 && dim != len(vector) {
		return nil, errors.New("incompatible navigation vector")
	}
	out := make([]float32, len(vector))
	norm = math.Sqrt(norm)
	for i, v := range vector {
		out[i] = float32(float64(v) / norm)
	}
	return out, nil
}

func navDot(a, b []float32) float64 {
	var score float64
	for i, v := range a {
		score += float64(v) * float64(b[i])
	}
	return score
}

func (r navRecord) documents() []string {
	if r.Type == nav.TypeNavDoc {
		return []string{r.DocID}
	}
	return r.Members
}

func (s *NavService) readIndex(ctx context.Context, b navSnapshot) (navTree, error) {
	tree := navTree{}
	if b.revision == 0 {
		return tree, nil
	}
	exists, err := s.store.ChunkStoreExists(ctx, b.base, b.kb.ID)
	if err != nil {
		return nil, err
	}
	if !exists {
		if len(b.names) > 0 {
			return nil, nav.ErrUnavailable
		}
		return tree, nil
	}
	req := types.SearchRequest{IndexNames: []string{b.base}, KbIDs: []string{b.kb.ID}, IncludeUnavailable: true,
		Filter:       map[string]any{"compile_kwd": navKind, "available_int": 0},
		SelectFields: []string{"id", "kb_id", "doc_id", "compile_kwd", "type_kwd", "parent_kwd", "content_with_weight", "available_int"},
		Limit:        navReadLimit}
	result, err := s.store.Search(ctx, &req)
	if err != nil {
		return nil, err
	}
	if result == nil || len(result.Chunks) > navReadLimit || result.Total != int64(len(result.Chunks)) {
		return nil, errors.New("incomplete navigation index")
	}
	dim := 0
	for _, row := range result.Chunks {
		var r navRecord
		raw, _ := row["content_with_weight"].(string)
		id, _ := row["id"].(string)
		if id == "" || row["kb_id"] != b.kb.ID || row["compile_kwd"] != navKind || fmt.Sprint(row["available_int"]) != "0" ||
			json.Unmarshal([]byte(raw), &r) != nil || row["type_kwd"] != r.Type || row["parent_kwd"] != r.Parent || r.Source == "" || strings.TrimSpace(r.Name) == "" {
			return nil, errors.New("invalid navigation row")
		}
		if _, exists := tree[id]; exists {
			return nil, errors.New("duplicate navigation identity")
		}
		switch r.Type {
		case nav.TypeNavDoc:
			if r.DocID == "" || r.DocID != row["doc_id"] || id != navID(navKind, b.tenant.ID, b.kb.ID, r.DocID) {
				return nil, errors.New("invalid navigation document")
			}
		case nav.TypeNavCluster:
			if r.DocID != "" || row["doc_id"] != b.kb.ID || len(r.Members) == 0 {
				return nil, errors.New("invalid navigation cluster")
			}
		default:
			return nil, errors.New("unknown navigation type")
		}
		if _, err := navUnit(r.Vector, dim); err != nil {
			return nil, err
		}
		dim = len(r.Vector)
		tree[id] = r
	}
	return tree, nil
}

func (s *NavService) published(ctx context.Context, tenant, dataset string) (navSnapshot, navTree, error) {
	b, err := s.snapshot(ctx, tenant, dataset, 0)
	if err != nil {
		return b, nil, err
	}
	rows, err := s.readIndex(ctx, b)
	if err != nil {
		return b, nil, err
	}
	leaves := make(map[string]bool)
	for id, r := range rows {
		if r.Type == nav.TypeNavDoc {
			name, ok := b.names[r.DocID]
			if !ok {
				delete(rows, id)
				continue
			}
			leaves[r.DocID] = true
			if strings.TrimSpace(name) != "" {
				r.Name = name
				rows[id] = r
			}
		}
	}
	for id, r := range rows {
		if r.Type == nav.TypeNavCluster && slices.ContainsFunc(r.Members, func(doc string) bool { return !leaves[doc] }) {
			// A summary can contain information from every member.
			delete(rows, id)
		}
	}
	parents := map[string]bool{navRoot: true}
	for _, r := range rows {
		if r.Type == nav.TypeNavCluster {
			parents[r.Name] = true
		}
	}
	for id, r := range rows {
		if !parents[r.Parent] {
			r.Parent = navRoot
			rows[id] = r
		}
	}
	return b, rows, nil
}
