package file

import (
	"testing"

	"multirag/internal/entity"
	"multirag/internal/ingestion/testutil"
)

func TestCompilationPageHistoryVisibility(t *testing.T) {
	db := testutil.SetupTestDB(t, &entity.CompilationVersion{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{})
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	svc := FileCommitService{DB: db}
	const slug = "entity/places/Oslo"
	for _, row := range []any{
		&entity.UserTenant{ID: "m", TenantID: "tenant", UserID: "reader", Role: "normal"},
		&entity.Knowledgebase{ID: "kb", TenantID: "tenant", Name: "Pages", CreatedBy: "writer", Permission: "team"},
		&entity.Document{ID: "doc", KbID: "kb", ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: "prior", KbID: "kb", ParserConfig: entity.JSONMap{}},
		&entity.CompilationVersion{ID: "a", TenantID: "tenant", KbID: "kb", FileID: "file", CreateTime: 1, Snapshot: entity.JSONMap{"slug": slug, "content_after": "editor", "diff": "+editor", "source_doc_ids": []string{"doc"}}},
		&entity.CompilationVersion{ID: "b", TenantID: "tenant", KbID: "kb", FileID: "file", CreateTime: 1, Snapshot: entity.JSONMap{"slug": slug, "content_after": "old", "diff": "-prior", "source_doc_ids": []string{"doc", "prior"}}},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	ctx := t.Context()
	check := func(n int) {
		t.Helper()
		versions, err := svc.Versions(ctx, "reader", "file")
		if err != nil || len(versions) != n {
			t.Fatal(err, versions)
		}
		for i, v := range versions {
			data, err := svc.CompilationCommit(ctx, "reader", "kb", "", slug, i+1, 1, true)
			if err != nil || data["total"] != int64(n) {
				t.Fatal(err, data)
			}
			summary := data["commits"].([]map[string]any)[0]
			if summary["content_after"] != nil || summary["diff"] != nil || summary["id"] != v["commit_id"] {
				t.Fatal(summary, v)
			}
		}
	}
	check(2)
	if err := db.Exec("UPDATE t_ai_documents SET status='0' WHERE id='prior'").Error; err != nil {
		t.Fatal(err)
	}
	check(1)
	if value, err := svc.CompilationCommit(ctx, "reader", "kb", "b", "", 1, 1, true); err != nil || value != nil {
		t.Fatal("revoked diff", value, err)
	}
}
