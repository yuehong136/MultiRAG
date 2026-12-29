package knowledgecompile

import (
	"context"
	"errors"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/entity"
)

func TestWikiEditFence(t *testing.T) {
	c, key, store := fixture(t)
	page := sample(key, "first", "# Earth", "pages")
	page["compile_kwd"], page["compilation_template_kind_kwd"], page["kc_kind"] = "wiki_page", "wiki", "page"
	page["kc_title"], page["kc_slug"], page["kc_page_type"] = "Earth", "concept/星 % #", "concept"
	stageRows(t, c.db, key, "first", "1", page)
	ctx := t.Context()
	if err := c.process(ctx, key, nil); err != nil {
		t.Fatal(err)
	}
	before, err := ReadPublication(ctx, c.db, key.TenantID, key.DatasetID)
	if err != nil || len(before.Rows) != 1 || before.Busy {
		t.Fatal(before, err)
	}
	id := text(before.Rows[0], "id")
	modelCalls, access := 0, 0
	encode := func(context.Context, string) ([]float32, error) { modelCalls++; return []float32{.8, .6}, nil }
	verify := func(*gorm.DB) error { access++; return nil }
	kb := &entity.Knowledgebase{ID: key.DatasetID, TenantID: key.TenantID}
	edit := WikiEdit{Content: "# Earth", Author: "writer"}
	run := func() (map[string]any, error) {
		return EditWikiPage(ctx, c.db, store, kb, before, id, edit, encode, verify)
	}
	if _, err := run(); err != nil || modelCalls != 0 {
		t.Fatal(err, modelCalls)
	}
	edit.Content = "# Earth\n\nNew text and [[concept/moon|Moon]]"
	saved, err := run()
	if err != nil || modelCalls != 1 || access != 2 || len(store.rows) != 1 || text(saved, "id") == id || store.rows[id] != nil {
		t.Fatal(err, access, store.rows)
	}
	updated := text(saved, "content_with_weight")
	if !strings.Contains(updated, "New text") || saved["kc_manual_edit"] != true || len(list(saved["kc_outlinks"])) != 1 {
		t.Fatal(saved)
	}
	var versions []entity.CompilationVersion
	if err := c.db.Find(&versions).Error; err != nil || len(versions) != 2 || versions[0].FileID != versions[1].FileID {
		t.Fatal(err, versions)
	}
	for _, v := range versions {
		if v.AuthorID == "writer" && (v.Snapshot["content_after"] != updated || !strings.Contains(text(v.Snapshot, "diff"), "+New text") || v.Snapshot["slug"] != "concept/concept/星 % #") {
			t.Fatal(v)
		}
	}
	if _, err := run(); !errors.Is(err, ErrPublicationChanged) {
		t.Fatal(err)
	}
	before, err = ReadPublication(ctx, c.db, key.TenantID, key.DatasetID)
	if err != nil {
		t.Fatal(err)
	}
	id = text(saved, "id")
	edit.Content = "second revision"
	denied := errors.New("source no longer readable")
	verify = func(*gorm.DB) error { return denied }
	if _, err := run(); !errors.Is(err, denied) {
		t.Fatal(err)
	}
	verify = func(*gorm.DB) error { return nil }
	store.failDelete = true
	if _, err := run(); err == nil || len(store.rows) != 1 || store.rows[id] == nil {
		t.Fatal(err, store.rows)
	}
	if err := c.db.Find(&versions).Error; err != nil || len(versions) != 2 {
		t.Fatal(err, versions)
	}
	var job entity.KnowledgeCompileJob
	if err := c.db.Take(&job).Error; err != nil || job.ClaimToken != "" || job.PendingRevision == 0 || job.Revision == job.Applied {
		t.Fatal(err, job)
	}
	if err := key.bind(c.db.Model(&entity.KnowledgeCompileJob{})).Update("retry_at", 0).Error; err != nil {
		t.Fatal(err)
	}
	if err := c.process(ctx, key, nil); err != nil {
		t.Fatal(err)
	}
	if err := c.db.Take(&job).Error; err != nil || job.PendingRevision != 0 || job.Revision != job.Applied || len(store.rows) != 1 || store.rows[id] == nil {
		t.Fatal(err, job)
	}
}

func TestWikiDiffHunk(t *testing.T) {
	if diff := wikiDiff("p", "same\none\nend\n", "same\ntwo\nend\n"); diff != "--- p\n+++ p\n@@ -2,1 +2,1 @@\n-one\n+two" {
		t.Fatal(diff)
	}
	if diff := wikiDiff("p", "", "one\n"); !strings.Contains(diff, "@@ -0,0 +1,1 @@") {
		t.Fatal(diff)
	}
	if diff := wikiDiff("p", "a\nb", "a\n"); !strings.Contains(diff, "-b\n\\ No newline") {
		t.Fatal(diff)
	}
}
