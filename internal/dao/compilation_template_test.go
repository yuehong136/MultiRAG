package dao_test

import (
	"context"
	"database/sql"
	"errors"
	"reflect"
	"testing"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

func TestCompilationTemplatesScratch(t *testing.T) {
	f := scratch.New(t)
	ctx := t.Context()
	migrate := func() {
		t.Helper()
		if err := f.DB.AutoMigrate(&entity.CompilationTemplateGroup{}); err != nil {
			t.Fatal(err)
		}
		var kind, nullable string
		var defaultValue sql.NullString
		if err := f.Read.QueryRowContext(ctx, "SELECT data_type, is_nullable, column_default FROM information_schema.columns WHERE table_schema='usr_ai' AND table_name='t_ai_compilation_template_groups' AND column_name='templates'").Scan(&kind, &nullable, &defaultValue); err != nil || kind != "jsonb" || nullable != "NO" || defaultValue.Valid {
			t.Fatal(kind, nullable, defaultValue, err)
		}
	}
	migrate()
	seed := func(id, tenant string, templates ...any) {
		t.Helper()
		if err := f.DB.Create(&entity.CompilationTemplateGroup{ID: id, TenantID: tenant, Name: id, Scope: "file", Templates: templates}).Error; err != nil {
			t.Fatal(err)
		}
	}
	a := map[string]any{"id": "a", "kind": "tree", "config": map[string]any{}}
	b := map[string]any{"id": "b", "kind": "list", "config": map[string]any{"entity": map[string]any{"fields": []any{"name", "code"}}}}
	seed("owned", "t", b, a)
	seed("other", "x", a)
	migrate()
	if err := f.DB.Exec("INSERT INTO t_ai_compilation_template_groups (id,tenant_id,name,scope,description) VALUES ('absent','t','missing','file','')").Error; err == nil {
		t.Fatal("database supplied a missing template list")
	}
	var count int
	if err := f.Read.QueryRowContext(ctx, "SELECT count(*) FROM usr_ai.t_ai_compilation_template_groups").Scan(&count); err != nil || count != 2 {
		t.Fatal(count, err)
	}
	for _, input := range []struct {
		group, child string
		want         []map[string]any
	}{
		{"owned", "", []map[string]any{b, a}}, {"", "a", []map[string]any{a}}, {"", "b", []map[string]any{b}},
	} {
		rows, err := dao.CompilationTemplates(ctx, f.DB, "t", input.group, input.child)
		if err != nil || !reflect.DeepEqual(rows, input.want) {
			t.Fatal(rows, err)
		}
	}
	seed("duplicate", "t", a)
	seed("empty", "t", []any{}...)
	for _, selection := range [][2]string{{"", "a"}, {"", "absent"}, {"", ""}, {"owned", "b"}, {"other", ""}, {"empty", ""}} {
		rows, err := dao.CompilationTemplates(ctx, f.DB, "t", selection[0], selection[1])
		if err == nil || len(rows) != 0 {
			t.Fatal(selection, rows, err)
		}
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := dao.CompilationTemplates(canceled, f.DB, "t", "owned", ""); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
