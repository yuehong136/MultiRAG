package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"slices"
	"strings"
	"time"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/service/nav"
	"multirag/internal/utility"
)

// Publication durably schedules a navigation pass simply by advancing applied.
// A worker that dies after publishing therefore needs no message redelivery.
func pendingNavigation(db *gorm.DB) *gorm.DB {
	now := time.Now().UnixMilli()
	return db.Model(&entity.KnowledgeCompileJob{}).
		Where("pending_revision=0 AND applied=revision AND nav_applied<applied AND claim_until<=? AND retry_at<=?", now, now)
}

// ReconcilePendingNavigation is the bounded repair pass for committed revisions.
func ReconcilePendingNavigation(ctx context.Context, db *gorm.DB, limit int) error {
	if db == nil || limit < 1 {
		return errors.New("invalid navigation sweep")
	}
	var jobs []entity.KnowledgeCompileJob
	if err := pendingNavigation(db.WithContext(ctx)).
		Select("tenant_id,dataset_id,revision").Order("retry_at,tenant_id,dataset_id").
		Limit(min(limit, 32)).Find(&jobs).Error; err != nil {
		return err
	}
	var failures error
	for _, job := range jobs {
		if err := ctx.Err(); err != nil {
			return errors.Join(failures, err)
		}
		failures = errors.Join(failures, ReconcileNavigation(ctx, db, job.TenantID, job.DatasetID, job.Revision))
	}
	return failures
}

// ReconcileNavigation never changes ordinary compilation manifests or applied.
// A concurrent worker, stale notification or already confirmed revision is a no-op.
func ReconcileNavigation(ctx context.Context, db *gorm.DB, tenantID, datasetID string, revision int64) (result error) {
	if db == nil || tenantID == "" || datasetID == "" || revision <= 0 {
		return errors.New("invalid navigation revision")
	}
	s := scheduler{db: db, ttl: 2 * time.Minute}
	c := claim{scope: scope{tenantID, datasetID}, token: utility.GenerateUUID(), revision: revision}
	acquired := c.bind(pendingNavigation(db.WithContext(ctx))).Where("revision=?", revision).
		Updates(map[string]any{"claim_token": c.token, "claim_until": time.Now().Add(s.ttl).UnixMilli()})
	if acquired.Error != nil || acquired.RowsAffected == 0 {
		return acquired.Error
	}
	defer func() {
		if result != nil {
			release, stop := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
			defer stop()
			result = errors.Join(result, s.release(release, c))
		}
	}()
	projector, ok := nav.GetNavService().(nav.Projector)
	if !ok {
		return nav.ErrUnavailable
	}
	if _, _, err := authorize(db.WithContext(ctx), c.scope, false); err != nil {
		return err
	}
	work, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- (consumer{scheduler: s}).heartbeat(work, c, nil, cancel) }()
	docs, err := navigationInputs(work, db, c)
	var apply func(context.Context) error
	if err == nil {
		apply, err = projector.PrepareNavigation(work, tenantID, datasetID, revision, docs)
	}
	err = errors.Join(err, work.Err())
	cancel()
	if err = errors.Join(err, <-done); err != nil {
		return err
	}
	if apply == nil {
		return nav.ErrUnavailable
	}
	write, stop := context.WithTimeout(ctx, time.Minute)
	defer stop()
	return c.fenced(write, db, func(tx *gorm.DB, _ *entity.Knowledgebase, job entity.KnowledgeCompileJob) error {
		if job.Applied != revision || job.PendingRevision != 0 || job.NavApplied >= revision {
			return errClaimLost
		}
		current, err := navigationInputs(write, tx, c)
		if err != nil {
			return err
		}
		if !reflect.DeepEqual(current, docs) {
			return errClaimLost
		}
		if err = apply(write); err != nil {
			return err
		}
		return updated(c.owned(tx).Where("pending_revision=0 AND applied=revision AND nav_applied<applied").
			Updates(map[string]any{"nav_applied": revision, "claim_token": "", "claim_until": 0, "retry_at": 0}))
	})
}

func navigationInputs(ctx context.Context, db *gorm.DB, c claim) ([]nav.UpsertDocInput, error) {
	rows, err := db.WithContext(ctx).Table("knowledge_compile_docs AS c").
		Select("c.doc_id,c.products,c.revision").
		Joins("JOIN t_ai_documents AS d ON d.id=c.doc_id AND d.kb_id=c.dataset_id").
		Where("c.tenant_id=? AND c.dataset_id=? AND d.status=?", c.TenantID, c.DatasetID, "1").
		Order("c.doc_id").Rows()
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []nav.UpsertDocInput
	for rows.Next() {
		var doc, raw string
		var revision int64
		if err := rows.Scan(&doc, &raw, &revision); err != nil {
			return nil, err
		}
		if revision > c.revision || revision <= 0 {
			return nil, errClaimLost
		}
		input, err := navigationInput(c.scope, doc, raw)
		if err != nil {
			return nil, err
		}
		if input.Summary != "" {
			out = append(out, input)
		}
	}
	return out, rows.Err()
}

// Tree roots outrank the page index regardless of template order. Other
// variants, graph copies, chapters without a summary and placeholders do not
// contribute. Keep source IDs for the selected summary only.
func navigationInput(key scope, doc, raw string) (nav.UpsertDocInput, error) {
	in := nav.UpsertDocInput{TenantID: key.TenantID, DatasetID: key.DatasetID, DocID: doc}
	var rows []map[string]any
	if json.Unmarshal([]byte(raw), &rows) != nil || len(rows) == 0 {
		return in, errInvalidProduct
	}
	var lines, templates []string
	seen := map[string]bool{}
	for _, row := range rows {
		kind := text(row, "compilation_template_kind_kwd")
		if !(kind == "tree" && row["kc_kind"] == "root" || kind == "page_index" && row["kc_kind"] == "entity") {
			continue
		}
		if strings.TrimSpace(text(row, "content_with_weight")) == "" {
			continue
		}
		p, err := product(key, doc, row)
		ids := list(row["compilation_template_ids"])
		if err != nil || row["scope_kwd"] != "doc" || row["available_int"] != float64(0) ||
			!slices.Equal(list(row["source_doc_ids"]), []string{doc}) || len(ids) == 0 {
			return in, errInvalidProduct
		}
		if kind == "tree" {
			if in.Summary == "" {
				in.CompileKind = kind
				in.Summary = strings.TrimSpace(p.Content)
				in.Embedding = p.Vector
				in.TemplateIDs = ids
			}
			continue
		}
		var chapter struct{ Name, Description, Discription string }
		if json.Unmarshal([]byte(p.Content), &chapter) != nil {
			continue
		}
		if chapter.Description == "" {
			chapter.Description = chapter.Discription
		}
		line := strings.Join(strings.Fields(chapter.Description), " ")
		name := strings.TrimSpace(chapter.Name)
		if line == "" || line == "-1" || name == "-1" {
			continue
		}
		if name != "" {
			line = name + ": " + line
		}
		if !seen[line] {
			lines = append(lines, line)
			seen[line] = true
		}
		for _, id := range ids {
			if !slices.Contains(templates, id) {
				templates = append(templates, id)
			}
		}
	}
	if in.Summary == "" && len(lines) > 0 {
		in.CompileKind = "page_index"
		in.Summary = strings.Join(lines, "\n")
		in.TemplateIDs = templates
	}
	return in, nil
}
