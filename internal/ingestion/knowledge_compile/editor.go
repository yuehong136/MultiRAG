package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"time"

	"github.com/google/uuid"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/engine"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/ingestion/component/knowledge_compiler/wiki"
)

// Publication is the last committed compiler view. Physical rows can already
// belong to an in-flight write, so callers must never enumerate the index.
type Publication struct {
	Revision, Applied int64
	Busy              bool
	Rows              []map[string]any
}

func ReadPublication(ctx context.Context, db *gorm.DB, tenant, dataset string) (Publication, error) {
	key := scope{tenant, dataset}
	var job entity.KnowledgeCompileJob
	err := key.bind(db.WithContext(ctx)).Take(&job).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return Publication{}, nil
	}
	if err != nil {
		return Publication{}, err
	}
	rows, err := manifest(key, job.Published)
	if err != nil {
		return Publication{}, err
	}
	return Publication{Revision: job.Revision, Applied: job.Applied, Busy: job.Revision != job.Applied || job.PendingRevision != 0 || job.ClaimToken != "", Rows: rows}, nil
}

// The Go producer stores the exact bare slug. It can itself start with the
// type name. Only version snapshots use the compound page key.
func WikiIdentity(row map[string]any) (string, string) {
	if row["compile_kwd"] != "wiki_page" || row["kc_kind"] != "page" {
		return "", ""
	}
	kind := text(row, "kc_page_type")
	if kind == "" {
		kind = "concept"
	}
	return kind, text(row, "kc_slug")
}

func WikiFileID(tenant, dataset, kind, slug string) string {
	return kc.StableRowID("wiki", tenant, dataset, kind, slug)
}

type WikiEdit struct {
	Author, Title, Comments, Content string
}

// Emit one exact changed hunk in linear time, even for large generated
// articles. Unchanged lines outside the hunk need not be stored again.
func wikiDiff(path, before, after string) string {
	lines := func(s string) []string {
		if s == "" {
			return nil
		}
		return strings.SplitAfter(s, "\n")
	}
	a, b := lines(before), lines(after)
	if len(a) > 0 && a[len(a)-1] == "" {
		a = a[:len(a)-1]
	}
	if len(b) > 0 && b[len(b)-1] == "" {
		b = b[:len(b)-1]
	}
	start := 0
	for start < min(len(a), len(b)) && a[start] == b[start] {
		start++
	}
	for min(len(a), len(b)) > start && a[len(a)-1] == b[len(b)-1] {
		a = a[:len(a)-1]
		b = b[:len(b)-1]
	}
	if len(a) == start && len(b) == start {
		return ""
	}
	var diff strings.Builder
	offset := func(n int) int {
		if n == start {
			return start
		}
		return start + 1
	}
	fmt.Fprintf(&diff, "--- %s\n+++ %s\n@@ -%d,%d +%d,%d @@\n", path, path, offset(len(a)), len(a)-start, offset(len(b)), len(b)-start)
	write := func(prefix string, lines []string) {
		for _, line := range lines {
			diff.WriteString(prefix)
			diff.WriteString(line)
			if !strings.HasSuffix(line, "\n") {
				diff.WriteString("\n\\ No newline at end of file\n")
			}
		}
	}
	write("-", a[start:])
	write("+", b[start:])
	return strings.TrimSuffix(diff.String(), "\n")
}

func recordWikiVersions(tx *gorm.DB, key scope, old, next []map[string]any, edit WikiEdit) error {
	prior := make(map[string]string)
	sources := map[string][]string{}
	for _, row := range old {
		if kind, slug := WikiIdentity(row); slug != "" {
			prior[kind+"/"+slug] = text(row, "content_with_weight")
			sources[kind+"/"+slug] = list(row["source_doc_ids"])
		}
	}
	seen := make(map[string]bool)
	var versions []entity.CompilationVersion
	for _, row := range next {
		kind, slug := WikiIdentity(row)
		if slug == "" {
			continue
		}
		path := kind + "/" + slug
		if seen[path] {
			return errInvalidProduct
		}
		seen[path] = true
		after := text(row, "content_with_weight")
		if after == prior[path] {
			continue
		}
		title := edit.Title
		if title == "" {
			title = "Compile Wiki page"
			if edit.Author != "" {
				title = "Edit Wiki page"
			}
		}
		versions = append(versions, entity.CompilationVersion{
			ID: strings.ReplaceAll(uuid.NewString(), "-", ""), TenantID: key.TenantID, KbID: key.DatasetID,
			FileID: WikiFileID(key.TenantID, key.DatasetID, kind, slug), AuthorID: edit.Author, Message: title,
			Snapshot: entity.JSONMap{"slug": path, "page_type_kwd": kind, "comments": edit.Comments,
				"source_doc_ids": union(sources[path], row["source_doc_ids"]), "content_after": after, "diff": wikiDiff(path, prior[path], after)},
		})
	}
	if len(versions) == 0 {
		return nil
	}
	return tx.CreateInBatches(&versions, 50).Error
}

var ErrPublicationChanged = errors.New("wiki publication changed")

// EditWikiPage uses the same durable intent and physical swap as automatic
// publication. Encode before taking locks, then recheck both the generation
// and the caller's read/write access to every source inside the fence.
func EditWikiPage(ctx context.Context, db *gorm.DB, store engine.DocEngine, kb *entity.Knowledgebase,
	before Publication, pageID string, edit WikiEdit,
	encode func(context.Context, string) ([]float32, error), verify func(*gorm.DB) error,
) (map[string]any, error) {
	if before.Busy || before.Applied == 0 {
		return nil, ErrPublicationChanged
	}
	key := scope{kb.TenantID, kb.ID}
	var target map[string]any
	titles := map[string]string{}
	var keep []map[string]any
	for _, row := range before.Rows {
		if kind, slug := WikiIdentity(row); slug != "" {
			titles[kind+"/"+slug] = text(row, "kc_title")
			if text(row, "id") == pageID {
				target = row
				continue
			}
		}
		// Existing section text and embeddings describe the old article.
		if row["parent_kwd"] == pageID && row["kc_kind"] == "section" && row["compile_kwd"] == "wiki_page" {
			continue
		}
		keep = append(keep, row)
	}
	if target == nil {
		return nil, ErrPublicationChanged
	}
	page, err := product(key, key.DatasetID, target)
	if err != nil {
		return nil, err
	}
	if !wiki.ApplyPageEdit(&page, edit.Content, key.DatasetID, titles) {
		return target, nil
	}
	if store == nil {
		return nil, errors.New("compilation index unavailable")
	}
	vector, err := encode(ctx, text(page.Meta, "title")+" "+text(page.Meta, "summary"))
	if err != nil {
		return nil, err
	}
	if len(vector) == 0 || len(vector) != len(page.Vector) {
		return nil, errors.New("wiki embedding dimension changed")
	}
	page.Variant = kc.VariantWiki
	page.Vector = vector
	data, err := datasetRows(key, []kc.Product{page}, keep)
	if err != nil {
		return nil, err
	}
	next, err := manifest(key, data)
	if err != nil {
		return nil, err
	}
	c := claim{scope: key, token: strings.ReplaceAll(uuid.NewString(), "-", ""), revision: before.Applied + 1}
	err = db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if _, _, err := authorize(tx, key, true); err != nil {
			return err
		}
		var job entity.KnowledgeCompileJob
		if err := key.bind(tx).Clauses(clause.Locking{Strength: "UPDATE"}).Take(&job).Error; err != nil {
			return err
		}
		if job.Revision != before.Applied || job.Applied != before.Applied || job.PendingRevision != 0 || job.ClaimToken != "" {
			return ErrPublicationChanged
		}
		// Only use the originally authorized rows from this publication.
		var rows []map[string]any
		if json.Unmarshal([]byte(job.Published), &rows) != nil || !reflect.DeepEqual(rows, before.Rows) {
			return ErrPublicationChanged
		}
		if err := verify(tx); err != nil {
			return err
		}
		return updated(key.bind(tx.Model(&entity.KnowledgeCompileJob{})).Where("revision=?", before.Applied).
			Updates(map[string]any{"revision": c.revision, "claim_token": c.token, "claim_until": time.Now().Add(time.Minute).UnixMilli(), "pending": data, "pending_revision": c.revision}))
	})
	if err != nil {
		return nil, err
	}
	w := writer{store: store, engineType: engine.Type(store)}
	if err = w.finish(ctx, db, c, preparedPublication{data: data}, next, edit, verify); err != nil {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 20*time.Second)
		defer cancel()
		if errors.Is(err, errClaimLost) {
			err = ErrPublicationChanged
		}
		return nil, errors.Join(err, (scheduler{db: db}).release(cleanup, c))
	}
	return next[len(next)-1], nil
}
