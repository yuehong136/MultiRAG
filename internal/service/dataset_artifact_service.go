package service

import (
	"context"
	"errors"
	"reflect"
	"slices"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	knowledgecompile "multirag/internal/ingestion/knowledge_compile"
	"multirag/internal/service/nav"
)

// DatasetArtifacts is a request-scoped view. Ownership always comes from
// SQL, never from a caller-provided tenant, template or index row.
type DatasetArtifacts struct {
	db       *gorm.DB
	user     string
	kb       entity.Knowledgebase
	writable bool
	store    engine.DocEngine
	docs     map[string]entity.Document
	pub      *knowledgecompile.Publication
}

func artifactConflict() error          { return &CompilationError{409, "Compilation changed. Please refresh."} }
func artifactInvalid(msg string) error { return &CompilationError{400, msg} }

func OpenDatasetArtifacts(ctx context.Context, db *gorm.DB, user, dataset string, store engine.DocEngine) (*DatasetArtifacts, error) {
	a := &DatasetArtifacts{db: db.WithContext(ctx), user: user, store: store}
	kb, write, err := a.access(a.db, dataset, false)
	if err != nil {
		return nil, err
	}
	a.kb, a.writable = kb, write
	return a, nil
}

func (a *DatasetArtifacts) access(db *gorm.DB, dataset string, lock bool) (entity.Knowledgebase, bool, error) {
	var kb entity.Knowledgebase
	query := dao.CompilationDatasets(db, a.user).Where("id=?", dataset)
	if lock {
		query = query.Clauses(clause.Locking{Strength: "SHARE"})
	}
	err := query.Take(&kb).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return kb, false, missingCompilation("Dataset not found")
	}
	if err != nil {
		return kb, false, err
	}
	membership := db.Model(&entity.UserTenant{}).Select("role").Where("tenant_id=? AND user_id=? AND status=? AND role IN ?", kb.TenantID, a.user, "1", []string{"owner", "admin", "normal"})
	if lock {
		membership = membership.Clauses(clause.Locking{Strength: "SHARE"})
	}
	var role string
	if err := membership.Take(&role).Error; err != nil {
		return kb, false, err
	}
	return kb, role == "owner" || role == "admin", nil
}

func (a *DatasetArtifacts) requireWrite() error {
	if !a.writable {
		return missingCompilation("Dataset not found")
	}
	return nil
}

func (a *DatasetArtifacts) documents(db *gorm.DB, lock bool) (map[string]entity.Document, error) {
	query := db.Select("id", "name", "pipeline_id", "parser_config", "run", "update_time").Where("kb_id=? AND status=?", a.kb.ID, "1")
	if lock {
		query = query.Clauses(clause.Locking{Strength: "SHARE"})
	}
	var docs []entity.Document
	if err := query.Find(&docs).Error; err != nil {
		return nil, err
	}
	out := make(map[string]entity.Document, len(docs))
	for _, doc := range docs {
		out[doc.ID] = doc
	}
	return out, nil
}

func (a *DatasetArtifacts) loadDocuments() error {
	var err error
	if a.docs == nil {
		a.docs, err = a.documents(a.db, false)
	}
	return err
}
func (a *DatasetArtifacts) publication(ctx context.Context) error {
	if err := a.loadDocuments(); err != nil {
		return err
	}
	if a.pub != nil {
		return nil
	}
	pub, err := knowledgecompile.ReadPublication(ctx, a.db, a.kb.TenantID, a.kb.ID)
	if err == nil {
		a.pub = &pub
	}
	return err
}

func (a *DatasetArtifacts) recheck(db *gorm.DB, write bool) error {
	kb, writable, err := a.access(db, a.kb.ID, write)
	if err != nil {
		return err
	}
	if kb.TenantID != a.kb.TenantID || a.writable != writable || !reflect.DeepEqual(kb, a.kb) {
		return artifactConflict()
	}
	if write && !writable {
		return missingCompilation("Dataset not found")
	}
	if a.docs != nil {
		docs, err := a.documents(db, write)
		if err != nil {
			return err
		}
		if !reflect.DeepEqual(a.docs, docs) {
			return artifactConflict()
		}
	}
	return nil
}

// Recheck after a potentially slow model or index operation, before exposing
// any rows. A new request must resolve the new membership and publication.
func (a *DatasetArtifacts) checked(data any) (any, error) {
	if err := a.recheck(a.db, false); err != nil {
		return nil, err
	}
	if a.pub != nil {
		var job entity.KnowledgeCompileJob
		result := a.db.Select("revision", "applied").Where("tenant_id=? AND dataset_id=?", a.kb.TenantID, a.kb.ID).Limit(1).Find(&job)
		if result.Error != nil {
			return nil, result.Error
		}
		if a.pub.Revision != job.Revision || a.pub.Applied != job.Applied {
			return nil, artifactConflict()
		}
	}
	return data, nil
}

func (a *DatasetArtifacts) visible(row map[string]any) bool {
	ids := artifactStrings(row["source_doc_ids"])
	if len(ids) == 0 {
		return false
	}
	for _, id := range ids {
		if _, ok := a.docs[id]; !ok {
			return false
		}
	}
	return true
}

func artifactText(row map[string]any, key string) string { value, _ := row[key].(string); return value }
func artifactStrings(raw any) []string {
	out := []string{}
	switch values := raw.(type) {
	case []string:
		for _, s := range values {
			if strings.TrimSpace(s) == "" {
				return out
			}
		}
		if values != nil {
			return slices.Clone(values)
		}
	case []any:
		for _, v := range values {
			s, ok := v.(string)
			if !ok || strings.TrimSpace(s) == "" {
				return []string{}
			}
			out = append(out, s)
		}
	}
	return out
}
func (a *DatasetArtifacts) indexName() string {
	name := "multirag_" + a.kb.TenantID
	if engine.Type(a.store) == engine.EngineInfinity {
		name += "_" + a.kb.Name
	}
	return name
}
func (a *DatasetArtifacts) Navigation(ctx context.Context, parent, keywords string) (any, error) {
	service := nav.GetNavService()
	if service == nil {
		return nil, nav.ErrUnavailable
	}
	var nodes []nav.NavNode
	var total int64
	var err error
	if parent == "" {
		nodes, total, err = service.ListClusters(ctx, a.kb.TenantID, a.kb.ID, keywords, 0, 10000)
	} else {
		nodes, total, err = service.ListChildren(ctx, a.kb.TenantID, a.kb.ID, parent, keywords, 0, 10000)
	}
	if err != nil {
		return nil, err
	}
	if nodes == nil {
		nodes = []nav.NavNode{}
	}
	return a.checked(map[string]any{"items": nodes, "total": total})
}

func (a *DatasetArtifacts) idle(db *gorm.DB, id *string) error {
	if id == nil || *id == "" {
		return nil
	}
	var n int64
	if err := db.Model(&entity.Task{}).Where("id=? AND progress>=0 AND progress<1", *id).Count(&n).Error; err != nil {
		return err
	}
	if n > 0 {
		return artifactConflict()
	}
	return nil
}
