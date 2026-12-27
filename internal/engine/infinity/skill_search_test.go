package infinity

import (
	"github.com/google/uuid"
	infinity "github.com/infiniflow/infinity-go-sdk"
	"multirag/internal/engine/types"
	"multirag/internal/testsupport"
	"strings"
	"testing"
)

func TestSkillDenseFilters(t *testing.T) {
	for _, tc := range []struct{ filter, question, want string }{
		{"", "", ""},
		{"", "voices", "filter_fulltext('content', 'voices')"},
		{"status = '0'", "voices", "(status = '0') AND filter_fulltext('content', 'voices')"},
	} {
		opts, err := infinityDenseOptions(tc.filter, []string{"content"}, tc.question, nil, false, true)
		if err != nil || opts["filter"] != tc.want {
			t.Fatal(opts, err)
		}
		if tc.want != "" {
			if _, err = infinity.ParseFilter(tc.want); err != nil {
				t.Fatal(err)
			}
		}
	}
	for _, req := range []*types.SearchRequest{{IndexNames: []string{"skill_a", "multirag_b"}}, {IndexNames: []string{"skill_a"}, KbIDs: []string{"b"}}} {
		if _, err := (&infinityEngine{}).Search(t.Context(), req); err == nil || !strings.Contains(err.Error(), "dedicated") {
			t.Fatal(err)
		}
	}
}

func TestSkillSearchInfinityScratch(t *testing.T) {
	cfg, _ := infinityScratchConfig(t)
	e, err := NewEngine(&cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer e.Close()
	writer, err := openMemoryConnection(t.Context(), &cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Disconnect()
	db, err := writer.GetDatabase(cfg.DBName)
	if err != nil {
		t.Fatal(err)
	}
	name := "skill_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	j := testsupport.NewCase(t)
	j.Event("reserve-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name})
	var columns infinity.TableSchema
	for _, field := range []string{"skill_id", "space_id", "folder_id", "name", "tags", "description", "content", "version", "status"} {
		columns = append(columns, &infinity.ColumnDefinition{Name: field, DataType: "varchar", Default: ""})
	}
	for _, field := range []string{"create_time", "update_time"} {
		columns = append(columns, &infinity.ColumnDefinition{Name: field, DataType: "bigint", Default: int64(0)})
	}
	columns = append(columns, &infinity.ColumnDefinition{Name: "q_4_vec", DataType: "vector,4,float"})
	tbl, err := db.CreateTable(name, columns, infinity.ConflictTypeError)
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if _, err := db.DropTable(name, infinity.ConflictTypeError); err != nil {
			t.Error(err)
		}
		verify, err := openMemoryConnection(t.Context(), &cfg)
		if err != nil {
			t.Error(err)
			return
		}
		defer verify.Disconnect()
		checked, err := verify.GetDatabase(cfg.DBName)
		if err != nil {
			t.Error(err)
			return
		}
		_, err = checked.GetTable(name)
		absent := missingMemoryTable(err)
		j.Event("cleanup-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "absent": absent})
		if !absent {
			t.Error("skill table survived", err)
		}
	}()
	if _, err = tbl.CreateIndex("ft_content", infinity.NewIndexInfo("content", infinity.IndexTypeFullText, map[string]string{"ANALYZER": "standard"}), infinity.ConflictTypeError, ""); err != nil {
		t.Fatal(err)
	}
	if _, err = tbl.Insert([]map[string]any{
		{"skill_id": "a", "status": "0", "content": "voices", "q_4_vec": []float32{1, 0, 0, 0}},
		{"skill_id": "b", "status": "1", "content": "other", "q_4_vec": []float32{1, 1, 0, 0}},
	}); err != nil {
		t.Fatal(err)
	}
	dense := &types.MatchDenseExpr{VectorColumnName: "q_4_vec", EmbeddingData: []float64{1, 0, 0, 0}, TopN: 4}
	text := &types.MatchTextExpr{Fields: []string{"content"}, MatchingText: "voices", TopN: 4}
	for _, tc := range []struct {
		exprs  []any
		filter map[string]any
		want   int
	}{
		{nil, nil, 2}, {nil, map[string]any{"status": "0"}, 1}, {[]any{dense}, nil, 2}, {[]any{text}, nil, 1}, {[]any{text, dense}, nil, 1},
	} {
		got, err := e.Search(t.Context(), &types.SearchRequest{IndexNames: []string{name}, Filter: tc.filter, MatchExprs: tc.exprs, Limit: 5})
		if err != nil || len(got.Chunks) != tc.want {
			t.Fatalf("matches %d want %d got %v err %v", len(tc.exprs), tc.want, got, err)
		}
		if tc.want == 1 && (got.Chunks[0]["status"] != "0" || got.Chunks[0]["skill_id"] != "a") {
			t.Fatal(got)
		}
	}
}
