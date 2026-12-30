package service

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	serverconfig "multirag/internal/server/config"
)

func TestNormalizeSQL_StripsThinkBlocks(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{"empty", "", ""},
		{"plain", "SELECT 1", "SELECT 1"},
		{"think block", "<think>x</think>SELECT 1", "SELECT 1"},
		{"code fence", "```sql\nSELECT 1\n```", "SELECT 1"},
		{"trailing semicolon", "SELECT 1;", "SELECT 1"},
		{"all of the above", "<think>x</think>```sql\nSELECT 1;\n```", "SELECT 1"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := normalizeSQL(c.in); got != c.want {
				t.Errorf("normalizeSQL(%q) = %q, want %q", c.in, got, c.want)
			}
		})
	}
}

// TestBuildSQLReference_Scalar covers the single-row scalar shortcut in
// buildSQLReference. The path mirrors the previous
// `TestRenderSQLAnswer_Scalar` but goes through the new entry point,
// which requires constructing a minimal OpenAIChatService.
func TestBuildSQLReference_Scalar(t *testing.T) {
	s := &ChatPipelineService{}
	ans, ref := s.buildSQLReference(
		context.Background(), nil, "", "",
		[]map[string]interface{}{{"count": 42.0}},
		"", "", nil, nil, true,
	)
	if ans != "42" {
		t.Errorf("buildSQLReference scalar answer = %q, want %q", ans, "42")
	}
	// Scalar branch returns empty chunks/doc_aggs and total=1.
	if chunks, _ := ref["chunks"].([]map[string]interface{}); len(chunks) != 0 {
		t.Errorf("scalar branch chunks = %v, want empty", chunks)
	}
	if total, _ := ref["total"].(int); total != 1 {
		t.Errorf("scalar branch total = %d, want 1", total)
	}
}

// TestBuildSQLReference_MultiRowTable covers the markdown-table branch
// (multi-row, multi-column) and verifies that display columns and rows
// render correctly. Mirrors the previous
// `TestRenderSQLAnswer_MultiRowTable`.
func TestBuildSQLReference_MultiRowTable(t *testing.T) {
	rows := []map[string]interface{}{
		{"id": 1.0, "name": "alice"},
		{"id": 2.0, "name": "bob"},
	}
	s := &ChatPipelineService{}
	ans, ref := s.buildSQLReference(
		context.Background(), nil, "", "select id, name from t",
		rows,
		"sys", "elasticsearch", nil, nil, true,
	)
	// No source columns → empty chunks/doc_aggs.
	if chunks, _ := ref["chunks"].([]map[string]interface{}); len(chunks) != 0 {
		t.Errorf("non-source path chunks = %v, want empty", chunks)
	}
	if !strings.Contains(ans, "|id|") || !strings.Contains(ans, "|name|") {
		t.Errorf("expected header row, got:\n%s", ans)
	}
	if !strings.Contains(ans, "|alice|") || !strings.Contains(ans, "|bob|") {
		t.Errorf("expected data rows, got:\n%s", ans)
	}
	if !strings.Contains(ans, "|------") {
		t.Errorf("expected separator row, got:\n%s", ans)
	}
}

// --- P4 _resolve_reference_metadata ---

// TestResolveReferenceMetadata covers the prompt_config + kwargs
// resolution (matches Python's
// `resolve_reference_metadata_preferences` at
// api/utils/reference_metadata_utils.py:22-62).
func TestNormalizeInternetFlag_PythonParity(t *testing.T) {
	tRue, fAlse := true, false
	cases := []struct {
		name string
		in   interface{}
		want *bool // nil means "couldn't interpret"
	}{
		// bool — straight through
		{"bool true", true, &tRue},
		{"bool false", false, &fAlse},

		// strings — case-insensitive, whitespace-trimmed, alias set
		{"string true", "true", &tRue},
		{"string TRUE", "TRUE", &tRue},
		{"string padded true", "  True  ", &tRue},
		{"string yes", "yes", &tRue},
		{"string on", "on", &tRue},
		{"string 1", "1", &tRue},
		{"string false", "false", &fAlse},
		{"string FALSE", "FALSE", &fAlse},
		{"string no", "no", &fAlse},
		{"string off", "off", &fAlse},
		{"string 0", "0", &fAlse},
		{"string empty", "", &fAlse},
		{"string unknown", "maybe", nil},

		// numerics — only 0 and 1 are valid (Python: `value in (0, 1)`)
		{"int 0", 0, &fAlse},
		{"int 1", 1, &tRue},
		{"int 2", 2, nil},
		{"int64 0", int64(0), &fAlse},
		{"int64 1", int64(1), &tRue},
		{"float64 0", 0.0, &fAlse},
		{"float64 1", 1.0, &tRue},
		{"float64 1.5", 1.5, nil},

		// other types → nil (couldn't interpret)
		{"nil", nil, nil},
		{"slice", []string{"true"}, nil},
		{"map", map[string]string{"a": "b"}, nil},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := normalizeInternetFlag(tc.in)
			switch {
			case tc.want == nil && got == nil:
				return
			case tc.want == nil && got != nil:
				t.Fatalf("input=%#v: want nil, got *%v", tc.in, *got)
			case tc.want != nil && got == nil:
				t.Fatalf("input=%#v: want *%v, got nil", tc.in, *tc.want)
			case *tc.want != *got:
				t.Fatalf("input=%#v: want *%v, got *%v", tc.in, *tc.want, *got)
			}
		})
	}
}

// TestShouldUseWebSearch_RequiresTavilyAndTruthyInternet pins the two
// conjuncts of Python's _should_use_web_search (dialog_service.py:122-126):
// tavily_api_key must be set on prompt_config AND the internet flag must
// normalize to explicit true.
func TestShouldUseWebSearch_RequiresTavilyAndTruthyInternet(t *testing.T) {
	svc := &ChatPipelineService{}
	padded := &entity.Chat{PromptConfig: entity.JSONMap{"tavily_api_key": " \ttvly-xxx\n "}}
	if !svc.shouldUseWebSearch(padded, true) || webSearchKey(padded) != "tvly-xxx" || padded.PromptConfig["tavily_api_key"] == "tvly-xxx" {
		t.Fatal("the provider must receive the trimmed key without changing saved settings")
	}
	withTavily := &entity.Chat{
		PromptConfig: entity.JSONMap{"tavily_api_key": "tvly-xxx"},
	}
	withoutTavily := &entity.Chat{
		PromptConfig: entity.JSONMap{},
	}
	nilPromptConfig := &entity.Chat{}

	cases := []struct {
		name   string
		dialog *entity.Chat
		flag   interface{}
		want   bool
	}{
		// disqualifying gates
		{"nil prompt_config", nilPromptConfig, true, false},
		{"empty tavily key", withoutTavily, true, false},
		{"whitespace only", &entity.Chat{PromptConfig: entity.JSONMap{"tavily_api_key": " \t\n "}}, true, false},
		{"non-string key", &entity.Chat{PromptConfig: entity.JSONMap{"tavily_api_key": true}}, true, false},
		{"tavily key + nil flag", withTavily, nil, false},
		{"tavily key + false bool", withTavily, false, false},
		{"tavily key + 'false' string", withTavily, "false", false},
		{"tavily key + unrecognized string", withTavily, "maybe", false},

		// enabling combinations — all of these were broken before
		// the normalizer fix and now work.
		{"tavily key + true bool", withTavily, true, true},
		{"tavily key + 'true' string", withTavily, "true", true},
		{"tavily key + 'yes' string (was broken)", withTavily, "yes", true},
		{"tavily key + 'on' string (was broken)", withTavily, "on", true},
		{"tavily key + '1' string (was broken)", withTavily, "1", true},
		{"tavily key + 1 int", withTavily, 1, true},
		{"tavily key + 1.0 float", withTavily, 1.0, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := svc.shouldUseWebSearch(tc.dialog, tc.flag); got != tc.want {
				t.Fatalf("dialog=%+v flag=%#v: want %v, got %v",
					tc.dialog.PromptConfig, tc.flag, tc.want, got)
			}
		})
	}
}

// --- P5 SQL retrieval parity helpers (Python use_sql alignment) ---

// TestRemoveRedundantSpaces mirrors common.string_utils.remove_redundant_spaces.
func TestRemoveRedundantSpaces(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		// Both passes run sequentially — pass 1 strips space after `(`,
		// pass 2 strips space before `)`, so both go.
		{"pass1+pass2 on ( world )", "hello ( world )", "hello (world)"},
		// Pass 2 strips space before `!`.
		{"pass2: space before !", "world !", "world!"},
		// Comma is not a boundary in pass 2 (it's in the negated set
		// along with `<` and `(`), so no change.
		{"comma not a boundary", "a , b", "a , b"},
		{"no match", "foo bar", "foo bar"},
		{"empty", "", ""},
		{"digit not a boundary", "abc 123", "abc 123"},
		{"left paren kept (no following space)", "(abc)", "(abc)"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := removeRedundantSpaces(tc.in); got != tc.want {
				t.Errorf("removeRedundantSpaces(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

// TestStripISOTimestamps verifies the dialog_service.py:1309 cleanup.
// The pattern `T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+Z)?\|` strips the
// timestamp + trailing pipe; the leading pipe/space is preserved (the
// function is meant to operate on the cell boundary). Python's
// `re.sub` has identical behavior.
func TestStripISOTimestamps(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{"basic T13:24:55|", "abc T13:24:55|def", "abc |def"},
		{"with ms T13:24:55.123Z|", "abc T13:24:55.123Z|def", "abc |def"},
		{"no match", "abc|def", "abc|def"},
		{"multiple", "x T01:02:03|y T04:05:06|z", "x |y |z"},
		{"no space before T", "abcT13:24:55|def", "abc|def"},
		{"empty", "", ""},
		// Realistic markdown cell: |2024-01-15T13:24:55| → |2024-01-15|
		{"realistic cell", "|2024-01-15T13:24:55|", "|2024-01-15|"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := stripISOTimestamps(tc.in); got != tc.want {
				t.Errorf("stripISOTimestamps(%q) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

// TestMapColumnName exercises the map_column_name algorithm at
// dialog_service.py:1238-1280.
func TestMapColumnName(t *testing.T) {
	fieldMap := map[string]interface{}{
		"title":      "Title",
		"issue_date": "Issue Date (/Day/Month/Year)",
		"docnm":      "Document Name",
		"docnm_kwd":  "Document Name",
	}
	cases := []struct {
		name string
		col  string
		fm   map[string]interface{}
		want string
	}{
		{"count(star) special case", "count(star)", nil, "COUNT(*)"},
		{"count(star) case-insensitive", "COUNT(STAR)", nil, "COUNT(*)"},
		{"AS alias in field_map", "json_extract_string(c, '$.title') AS title", fieldMap, "Title"},
		{"AS alias not in field_map, case-insensitive", "fn() AS TITLE", fieldMap, "Title"},
		{"AS alias unknown, return as-is", "fn() AS unknown_alias", fieldMap, "unknown_alias"},
		{"direct match", "title", fieldMap, "Title"},
		{"direct case-insensitive", "TITLE", fieldMap, "Title"},
		{"no match, bulk replace", "json_extract_string(c, '$.title')", fieldMap, "json_extract_string(c, '$.Title')"},
		// `(/.*|...)` matches "/Day/Month/Year)" and replaces with "".
		// The leading `(` is left intact — this matches Python's
		// `re.sub` behavior exactly.
		{"paren suffix stripped", "issue_date", fieldMap, "Issue Date ("},
		{"empty field map returns alias", "fn() AS foo", map[string]interface{}{}, "foo"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fm := tc.fm
			if fm == nil && tc.name == "count(star) special case" || tc.name == "count(star) case-insensitive" {
				fm = map[string]interface{}{}
			}
			if got := mapColumnName(tc.col, fm); got != tc.want {
				t.Errorf("mapColumnName(%q) = %q, want %q", tc.col, got, tc.want)
			}
		})
	}
}

// TestChunkKBIDForDoc mirrors _chunk_kb_id_for_doc at dialog_service.py:56-59.
func TestChunkKBIDForDoc(t *testing.T) {
	cases := []struct {
		name    string
		rowDict map[string]interface{}
		kbIDs   []string
		docID   interface{}
		want    string
	}{
		{
			name:    "single kb returns kbIDs[0]",
			rowDict: map[string]interface{}{},
			kbIDs:   []string{"kb_a"},
			docID:   "doc1",
			want:    "kb_a",
		},
		{
			name:    "multi kb with kb_id in row",
			rowDict: map[string]interface{}{"kb_id": "kb_b"},
			kbIDs:   []string{"kb_a", "kb_b"},
			docID:   "doc1",
			want:    "kb_b",
		},
		{
			name:    "multi kb with kb_id_kwd in row (no kb_id)",
			rowDict: map[string]interface{}{"kb_id_kwd": "kb_c"},
			kbIDs:   []string{"kb_a", "kb_b"},
			docID:   "doc1",
			want:    "kb_c",
		},
		{
			name:    "multi kb with neither returns empty",
			rowDict: map[string]interface{}{},
			kbIDs:   []string{"kb_a", "kb_b"},
			docID:   "doc1",
			want:    "",
		},
		{
			name:    "multi kb with empty kb_id falls through to kb_id_kwd",
			rowDict: map[string]interface{}{"kb_id": "", "kb_id_kwd": "kb_d"},
			kbIDs:   []string{"kb_a", "kb_b"},
			docID:   "doc1",
			want:    "kb_d",
		},
		{
			name:    "no kbIDs falls through to row lookup",
			rowDict: map[string]interface{}{"kb_id": "kb_a"},
			kbIDs:   nil,
			docID:   "doc1",
			want:    "kb_a",
		},
		{
			name:    "no kbIDs and no row kb_id returns empty",
			rowDict: map[string]interface{}{},
			kbIDs:   nil,
			docID:   "doc1",
			want:    "",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := chunkKBIDForDoc(tc.rowDict, tc.kbIDs, tc.docID); got != tc.want {
				t.Errorf("chunkKBIDForDoc = %q, want %q", got, tc.want)
			}
		})
	}
}

// TestCleanCellValue verifies the per-cell rendering at
// dialog_service.py:1298 (remove_redundant_spaces + replace None with space).
func TestCleanCellValue(t *testing.T) {
	cases := []struct {
		name string
		in   interface{}
		want string
	}{
		{"string", "hello", "hello"},
		{"float", 42.0, "42"},
		{"int", 42, "42"},
		{"None string literal", "None", " "},
		{"string with redundant space after (", "( world", "(world"},
		{"empty", "", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := cleanCellValue(tc.in); got != tc.want {
				t.Errorf("cleanCellValue(%v) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

// TestExtractSourceColumnIndexes verifies stable sorted column ordering
// and case-insensitive source-column detection.
func TestExtractSourceColumnIndexes(t *testing.T) {
	rows := []map[string]interface{}{
		{"DOC_ID": "d1", "docnm_kwd": "Doc1", "title": "T1", "kb_id": "k1"},
	}
	docIDIdx, docNameIdx, kbIDIdx, columns := extractSourceColumnIndexes(rows)
	if len(docIDIdx) != 1 {
		t.Errorf("expected 1 doc_id index, got %d", len(docIDIdx))
	}
	if len(docNameIdx) != 1 {
		t.Errorf("expected 1 doc_name index, got %d", len(docNameIdx))
	}
	if len(kbIDIdx) != 1 {
		t.Errorf("expected 1 kb_id index, got %d", len(kbIDIdx))
	}
	// Columns must be sorted alphabetically: DOC_ID, docnm_kwd, kb_id, title
	wantCols := []string{"DOC_ID", "docnm_kwd", "kb_id", "title"}
	if !reflect.DeepEqual(columns, wantCols) {
		t.Errorf("columns = %v, want %v", columns, wantCols)
	}
	// Empty rows returns empty slices.
	emptyDocID, _, _, _ := extractSourceColumnIndexes(nil)
	if len(emptyDocID) != 0 {
		t.Errorf("empty rows docIDIdx = %v, want empty", emptyDocID)
	}
}

// TestBuildChunkFetchSQL checks that only predicates survive the citation projection.
func TestBuildChunkFetchSQL(t *testing.T) {
	cases := []struct {
		name      string
		sql       string
		multiKB   bool
		wantSQL   string
		wantFound bool
	}{
		{
			name:      "WHERE + GROUP BY (extracts up to GROUP BY)",
			sql:       "select count(*) from t where x = 1 group by y",
			multiKB:   false,
			wantSQL:   `select "doc_id", "docnm_kwd" from "t" where "x" = 1 limit 20`,
			wantFound: true,
		},
		{
			name:      "WHERE only, single KB, no limit",
			sql:       "select * from t where x = 1",
			multiKB:   false,
			wantSQL:   `select "doc_id", "docnm_kwd" from "t" where "x" = 1 limit 20`,
			wantFound: true,
		},
		{
			name:      "WHERE only, multi KB adds kb_id column",
			sql:       "select * from t where x = 1",
			multiKB:   true,
			wantSQL:   `select "doc_id", "docnm_kwd", "kb_id" from "t" where "x" = 1 limit 20`,
			wantFound: true,
		},
		{
			name:      "WHERE + ORDER BY + LIMIT 5 (suffixes dropped, no extra limit)",
			sql:       "select * from t where x = 1 order by y limit 5",
			multiKB:   false,
			wantSQL:   `select "doc_id", "docnm_kwd" from "t" where "x" = 1 limit 20`,
			wantFound: true,
		},
		{
			name:      "no WHERE returns not-found",
			sql:       "select * from t",
			multiKB:   false,
			wantSQL:   "",
			wantFound: false,
		},
		{
			name:      "case-insensitive where (output uses lowercase where)",
			sql:       "select * from t WHERE x = 1",
			multiKB:   false,
			wantSQL:   `select "doc_id", "docnm_kwd" from "t" where "x" = 1 limit 20`,
			wantFound: true,
		},
		{
			name:      "Infinity expectedCol is docnm (not _kwd)",
			sql:       "select * from t where x = 1",
			multiKB:   false,
			wantSQL:   `select "doc_id", "docnm" from "t" where "x" = 1 limit 20`,
			wantFound: true,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			expectedCol := "docnm_kwd"
			if tc.name == "Infinity expectedCol is docnm (not _kwd)" {
				expectedCol = "docnm"
			}
			gotSQL, gotFound := buildChunkFetchSQL(tc.sql, "t", expectedCol, tc.multiKB)
			if gotFound != tc.wantFound {
				t.Errorf("found = %v, want %v", gotFound, tc.wantFound)
			}
			if gotSQL != tc.wantSQL {
				t.Errorf("sql = %q, want %q", gotSQL, tc.wantSQL)
			}
		})
	}
}

// TestToIfaceSlice verifies the slice type conversion for the call-site
// contract at chat_pipeline.go:3846.
func TestToIfaceSlice(t *testing.T) {
	in := []map[string]interface{}{
		{"a": 1},
		{"b": 2},
	}
	out := toIfaceSlice(in)
	if len(out) != 2 {
		t.Fatalf("len = %d, want 2", len(out))
	}
	if _, ok := out[0].(map[string]interface{}); !ok {
		t.Errorf("element 0 type = %T, want map[string]interface{}", out[0])
	}
}

// TestExpectedDocNameColumn verifies the engine→column name mapping.
func TestExpectedDocNameColumn(t *testing.T) {
	if got := expectedDocNameColumn("infinity"); got != "docnm" {
		t.Errorf("infinity = %q, want docnm", got)
	}
	if got := expectedDocNameColumn("oceanbase"); got != "docnm_kwd" {
		t.Errorf("oceanbase = %q, want docnm_kwd", got)
	}
	if got := expectedDocNameColumn("elasticsearch"); got != "docnm_kwd" {
		t.Errorf("elasticsearch = %q, want docnm_kwd", got)
	}
	if got := expectedDocNameColumn("opensearch"); got != "docnm_kwd" {
		t.Errorf("opensearch = %q, want docnm_kwd", got)
	}
	if got := expectedDocNameColumn("unknown"); got != "docnm_kwd" {
		t.Errorf("unknown = %q, want docnm_kwd", got)
	}
}

// TestIsAggregateSQL matches the regex from dialog_service.py:974.
func TestIsAggregateSQL(t *testing.T) {
	cases := []struct {
		sql  string
		want bool
	}{
		{"select count(*) from t", true},
		{"select sum(x) from t", true},
		{"select avg(x) from t", true},
		{"select max(x), min(y) from t", true},
		{"select count(distinct x) from t", true},
		{"select * from t where x = 1", false},
		{"select distinct x from t", false}, // bare DISTINCT without ( ) doesn't match
		{"", false},
	}
	for _, tc := range cases {
		t.Run(tc.sql, func(t *testing.T) {
			if got := isAggregateSQL(tc.sql); got != tc.want {
				t.Errorf("isAggregateSQL(%q) = %v, want %v", tc.sql, got, tc.want)
			}
		})
	}
}

// sqlFakeEngine is a minimal in-memory engine.DocEngine stub for
// testing fetchAggregateChunks / buildSQLReference without a real
// engine. It embeds engine.DocEngine to satisfy the interface (the
// embedded methods will panic if accidentally called, which is the
// intended loud-failure mode).
type sqlFakeEngine struct {
	engine.DocEngine
	engineType string
	sqlCalls   *[]string
	rowsBySQL  map[string][]map[string]interface{}
	errBySQL   map[string]error
	runSQL     func(ctx context.Context, table, sqlText string, kbIDs []string) ([]map[string]interface{}, error)
}

func (f *sqlFakeEngine) GetType() string { return f.engineType }
func (f *sqlFakeEngine) RunSQL(ctx context.Context, table, sqlText string, kbIDs []string, format string) ([]map[string]interface{}, error) {
	if f.runSQL != nil {
		return f.runSQL(ctx, table, sqlText, kbIDs)
	}
	if f.sqlCalls != nil {
		*f.sqlCalls = append(*f.sqlCalls, sqlText)
	}
	if f.errBySQL != nil {
		if err, ok := f.errBySQL[sqlText]; ok {
			return nil, err
		}
	}
	if f.rowsBySQL != nil {
		if rows, ok := f.rowsBySQL[sqlText]; ok {
			return rows, nil
		}
	}
	return nil, nil
}

// TestFetchAggregateChunks_SkipsInfinityMultiKB verifies the
// Infinity multi-KB short-circuit (mirrors Python's add_kb_filter
// no-op for Infinity).
func TestFetchAggregateChunks_SkipsInfinityMultiKB(t *testing.T) {
	sqlEngine := &sqlFakeEngine{engineType: "infinity"}
	s := &ChatPipelineService{}
	chunks, docAggs := s.fetchAggregateChunks(
		context.Background(), sqlEngine, "t",
		"select count(*) from t where x = 1",
		"docnm", []string{"kb_a", "kb_b"},
	)
	if chunks != nil || docAggs != nil {
		t.Errorf("expected nil chunks/docAggs on Infinity multi-KB, got %v / %v", chunks, docAggs)
	}
}

// TestFetchAggregateChunks_SingleKBSuccess verifies the secondary fetch
// path populates chunks and doc_aggs correctly.
func TestFetchAggregateChunks_SingleKBSuccess(t *testing.T) {
	chunksSQL := `select "doc_id", "docnm_kwd" from "t" where "x" = 1 limit 20`
	sqlEngine := &sqlFakeEngine{
		engineType: "elasticsearch",
		rowsBySQL: map[string][]map[string]interface{}{
			chunksSQL: {
				{"doc_id": "d1", "docnm_kwd": "Doc1"},
				{"doc_id": "d2", "docnm_kwd": "Doc2"},
				{"doc_id": "d1", "docnm_kwd": "Doc1"},
			},
		},
	}
	s := &ChatPipelineService{}
	chunks, docAggs := s.fetchAggregateChunks(
		context.Background(), sqlEngine, "t",
		"select count(*) from t where x = 1",
		"docnm_kwd", []string{"kb_a"},
	)
	if len(chunks) != 3 {
		t.Fatalf("chunks len = %d, want 3", len(chunks))
	}
	if len(docAggs) != 2 {
		t.Fatalf("docAggs len = %d, want 2", len(docAggs))
	}
	// d1 appears twice → count=2; d2 once → count=1.
	counts := map[string]int{}
	for _, agg := range docAggs {
		counts[agg["doc_id"].(string)] = agg["count"].(int)
	}
	if counts["d1"] != 2 || counts["d2"] != 1 {
		t.Errorf("counts = %v, want d1=2, d2=1", counts)
	}
	// Single-kb: each chunk gets kb_id from the dialog's kb list.
	for i, c := range chunks {
		if c["kb_id"] != "kb_a" {
			t.Errorf("chunks[%d].kb_id = %v, want kb_a", i, c["kb_id"])
		}
	}
}

// TestFetchAggregateChunks_NoWhereClause verifies the no-WHERE early
// return (matches Python's aggregate fallback at L1365).
func TestFetchAggregateChunks_NoWhereClause(t *testing.T) {
	sqlEngine := &sqlFakeEngine{engineType: "elasticsearch"}
	s := &ChatPipelineService{}
	chunks, docAggs := s.fetchAggregateChunks(
		context.Background(), sqlEngine, "t",
		"select count(*) from t",
		"docnm_kwd", []string{"kb_a"},
	)
	if chunks != nil || docAggs != nil {
		t.Errorf("expected nil on no-WHERE, got %v / %v", chunks, docAggs)
	}
}

// TestFetchAggregateChunks_RunSQLError verifies graceful failure.
func TestFetchAggregateChunks_RunSQLError(t *testing.T) {
	sqlEngine := &sqlFakeEngine{
		engineType: "elasticsearch",
		runSQL: func(ctx context.Context, table, sqlText string, kbIDs []string) ([]map[string]interface{}, error) {
			return nil, fmt.Errorf("engine boom")
		},
	}
	s := &ChatPipelineService{}
	chunks, docAggs := s.fetchAggregateChunks(
		context.Background(), sqlEngine, "t",
		"select count(*) from t where x = 1",
		"docnm_kwd", []string{"kb_a"},
	)
	if chunks != nil || docAggs != nil {
		t.Errorf("expected nil on RunSQL error, got %v / %v", chunks, docAggs)
	}
}

// TestBuildSQLReference_EmptyRows verifies the empty-rows path.
func TestBuildSQLReference_EmptyRows(t *testing.T) {
	s := &ChatPipelineService{}
	ans, ref := s.buildSQLReference(
		context.Background(), nil, "", "", nil,
		"", "", nil, nil, true,
	)
	if ans != "No results." {
		t.Errorf("ans = %q, want %q", ans, "No results.")
	}
	if total, _ := ref["total"].(int); total != 0 {
		t.Errorf("total = %d, want 0", total)
	}
}

// TestBuildSQLReference_NonAggregateWithSourceColumns verifies that
// chunks and doc_aggs are populated from rows when source columns
// are present.
func TestBuildSQLReference_NonAggregateWithSourceColumns(t *testing.T) {
	rows := []map[string]interface{}{
		{"doc_id": "d1", "docnm_kwd": "Doc1", "title": "T1"},
		{"doc_id": "d2", "docnm_kwd": "Doc2", "title": "T2"},
	}
	kbs := []*entity.Knowledgebase{{ID: "kb_a"}}
	s := &ChatPipelineService{}
	ans, ref := s.buildSQLReference(
		context.Background(), nil, "t", "select doc_id, docnm_kwd, title from t",
		rows, "", "elasticsearch", kbs, nil, true,
	)
	plain, empty := s.buildSQLReference(t.Context(), nil, "t", "select doc_id, docnm_kwd, title from t", rows, "", "elasticsearch", kbs, nil, false)
	if plain != "|title|\n|------|\n|T1|\n|T2|" || len(empty) != 0 {
		t.Fatal("unexpected source columns or markers", plain, empty)
	}
	if !strings.Contains(ans, "Source|") {
		t.Errorf("expected Source column in answer, got:\n%s", ans)
	}
	if !strings.Contains(ans, "##0$$") || !strings.Contains(ans, "##1$$") {
		t.Errorf("expected ##N$$ citation markers, got:\n%s", ans)
	}
	chunks, _ := ref["chunks"].([]map[string]interface{})
	if len(chunks) != 2 {
		t.Fatalf("chunks len = %d, want 2", len(chunks))
	}
	docAggs, _ := ref["doc_aggs"].([]map[string]interface{})
	if len(docAggs) != 2 {
		t.Fatalf("docAggs len = %d, want 2", len(docAggs))
	}
	// Each public citation must carry dataset_id from the single-KB dialog.
	for i, cm := range chunks {
		if cm["dataset_id"] != "kb_a" {
			t.Errorf("chunks[%d].dataset_id = %v, want kb_a", i, cm["dataset_id"])
		}
	}
}

// TestBuildSQLReference_AggregateMissingSourceColumnsSecondaryFetch
// verifies that an aggregate SQL with no source columns triggers the
// secondary fetch and uses its result for chunks/doc_aggs.
//
// The test uses a multi-cell aggregate (1 row, 2 columns) to avoid the
// scalar shortcut at the top of buildSQLReference.
func TestBuildSQLReference_AggregateMissingSourceColumnsSecondaryFetch(t *testing.T) {
	rows := []map[string]interface{}{
		{"count": 42.0, "label": "total"},
	}
	chunksSQL := `select "doc_id", "docnm_kwd" from "t" where "x" = 1 limit 20`
	sqlEngine := &sqlFakeEngine{
		engineType: "elasticsearch",
		rowsBySQL: map[string][]map[string]interface{}{
			chunksSQL: {
				{"doc_id": "d1", "docnm_kwd": "Doc1"},
			},
		},
	}
	kbs := []*entity.Knowledgebase{{ID: "kb_a"}}
	s := &ChatPipelineService{}
	ans, ref := s.buildSQLReference(
		context.Background(), sqlEngine, "t",
		"select count(*) from t where x = 1",
		rows, "", "elasticsearch", kbs, nil, true,
	)
	// Multi-cell aggregate → renders as a table, not a scalar.
	if !strings.Contains(ans, "|42|") {
		t.Errorf("ans = %q, want to contain |42|", ans)
	}
	chunks, _ := ref["chunks"].([]map[string]interface{})
	if len(chunks) != 1 {
		t.Errorf("chunks len = %d, want 1 (from secondary fetch)", len(chunks))
	} else if chunks[0]["dataset_id"] != "kb_a" || chunks[0]["document_id"] == "" || chunks[0]["kb_id"] != nil {
		t.Fatalf("unexpected aggregate citation: %#v", chunks[0])
	}
}

// TestBuildSQLReference_NonAggregateMissingSourceEmptyRefs verifies
// that non-aggregate SQL without source columns returns the table but
// empty chunks/doc_aggs (Python's best-effort path at L1367).
func TestBuildSQLReference_NonAggregateMissingSourceEmptyRefs(t *testing.T) {
	rows := []map[string]interface{}{
		{"title": "T1"},
		{"title": "T2"},
	}
	s := &ChatPipelineService{}
	ans, ref := s.buildSQLReference(
		context.Background(), nil, "t", "select title from t",
		rows, "", "elasticsearch", nil, nil, true,
	)
	if !strings.Contains(ans, "T1") || !strings.Contains(ans, "T2") {
		t.Errorf("expected table data in answer, got:\n%s", ans)
	}
	if strings.Contains(ans, "Source|") {
		t.Errorf("expected no Source column, got:\n%s", ans)
	}
	chunks, _ := ref["chunks"].([]map[string]interface{})
	if len(chunks) != 0 {
		t.Errorf("chunks = %v, want empty", chunks)
	}
	docAggs, _ := ref["doc_aggs"].([]interface{})
	if len(docAggs) != 0 {
		t.Errorf("docAggs = %v, want empty", docAggs)
	}
}

// TestBuildSQLReference_DisplayNameTranslation verifies that column
// names are translated via the field_map.
func TestBuildSQLReference_DisplayNameTranslation(t *testing.T) {
	rows := []map[string]interface{}{
		{"doc_id": "d1", "docnm_kwd": "Doc1", "title": "Hello"},
	}
	fieldMap := map[string]interface{}{"title": "My Title"}
	s := &ChatPipelineService{}
	ans, _ := s.buildSQLReference(
		context.Background(), nil, "t", "select doc_id, docnm_kwd, title from t",
		rows, "", "elasticsearch", nil, fieldMap, true,
	)
	if !strings.Contains(ans, "|My Title|") {
		t.Errorf("expected translated column name, got:\n%s", ans)
	}
	if strings.Contains(ans, "|title|") {
		t.Errorf("raw column name should not appear, got:\n%s", ans)
	}
}

// TestBuildSQLReference_ISOTimestampStripped verifies that ISO
// timestamps in cell values are stripped from the rendered table.
func TestBuildSQLReference_ISOTimestampStripped(t *testing.T) {
	rows := []map[string]interface{}{
		{"doc_id": "d1", "docnm_kwd": "Doc1", "created_at": "2024-01-15T13:24:55"},
	}
	s := &ChatPipelineService{}
	ans, _ := s.buildSQLReference(
		context.Background(), nil, "t", "select doc_id, docnm_kwd, created_at from t",
		rows, "", "elasticsearch", nil, nil, true,
	)
	if strings.Contains(ans, "T13:24:55") {
		t.Errorf("expected ISO timestamp stripped, got:\n%s", ans)
	}
	if !strings.Contains(ans, "2024-01-15") {
		t.Errorf("expected date portion preserved, got:\n%s", ans)
	}
}

func TestChatSQLCountUsesAuthorizedPhysicalTable(t *testing.T) {
	kb := &entity.Knowledgebase{ID: "11111111111111111111111111111111", TenantID: "22222222222222222222222222222222"}
	for _, engineType := range []serverconfig.EngineType{"elasticsearch", "infinity", "serenedb"} {
		t.Run(string(engineType), func(t *testing.T) {
			var rows []map[string]interface{}
			expected := "multirag_" + kb.TenantID
			if engineType == "infinity" {
				expected += "_" + kb.ID
			}
			driver := &sqlFakeEngine{runSQL: func(ctx context.Context, table, query string, ids []string) ([]map[string]interface{}, error) {
				if table != expected || !strings.Contains(strings.ToLower(query), "count(") || len(ids) != 1 || ids[0] != kb.ID {
					t.Errorf("unexpected scope: %q %q %v", table, query, ids)
				}
				return rows, nil
			}}
			pipeline := &ChatPipelineService{chunks: &ChunkService{docEngine: driver, engineType: engineType}}
			peer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				json.NewEncoder(w).Encode(map[string]any{"choices": []any{map[string]any{"message": map[string]any{"content": "SELECT COUNT(*) AS rows FROM " + expected}}}})
			}))
			defer peer.Close()
			name, key := "sql-test", "test"
			model := models.NewChatModel(models.NewOpenAIModel(map[string]string{"default": peer.URL}, models.URLSuffix{Chat: "chat"}), &name, &models.APIConfig{APIKey: &key, Context: t.Context()})
			run := func() (map[string]interface{}, error) {
				return pipeline.useSQL(t.Context(), &entity.Chat{TenantID: "dialog-owner"}, []*entity.Knowledgebase{kb}, "How many rows are in the table?", model, map[string]interface{}{"name": "name"}, true, nil)
			}
			if out, err := run(); err != nil || out != nil {
				t.Fatal("empty SQL must fall back", out, err)
			}
			rows = []map[string]interface{}{{"count": 7}}
			if out, err := run(); err != nil || out["answer"] != "7" {
				t.Fatal("SQL count", out, err)
			}
		})
	}
}

func TestChatSQLRepairPreservesScopeAndCitationChoice(t *testing.T) {
	kb := &entity.Knowledgebase{ID: strings.Repeat("1", 32), TenantID: strings.Repeat("2", 32)}
	doc := strings.Repeat("3", 32)
	table := "multirag_" + kb.TenantID
	for _, quote := range []bool{false, true} {
		t.Run(fmt.Sprintf("quote=%t", quote), func(t *testing.T) {
			var calls int
			driver := &sqlFakeEngine{runSQL: func(_ context.Context, gotTable, query string, ids []string) ([]map[string]interface{}, error) {
				calls++
				scope := fmt.Sprintf("\"kb_id\" = '%s' and \"doc_id\" = '%s'", kb.ID, doc)
				if gotTable != table || !reflect.DeepEqual(ids, []string{kb.ID}) || !strings.Contains(query, scope) {
					t.Fatalf("unexpected retrieval scope: %s %s %v", gotTable, query, ids)
				}
				if calls == 1 {
					return nil, fmt.Errorf("controlled first execution error")
				}
				if !strings.Contains(query, "where (\"available_int\" = 1 or \"available_int\" = 2) and "+scope) {
					t.Fatalf("repaired predicate must be grouped and scoped: %s", query)
				}
				if calls == 2 {
					return []map[string]any{{"count": 7, "maximum": 9}}, nil
				}
				if calls != 3 || !quote || !strings.HasPrefix(query, "select \"doc_id\", \"docnm_kwd\"") {
					t.Fatalf("unexpected source query: %s", query)
				}
				return []map[string]any{{"doc_id": doc, "docnm_kwd": "allowed.csv"}}, nil
			}}
			pipeline := &ChatPipelineService{chunks: &ChunkService{docEngine: driver, engineType: "serenedb"}}
			peer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				repaired := "SELECT COUNT(*) AS rows, MAX(available_int) AS maximum FROM " + table + " WHERE available_int = 1 OR available_int = 2"
				json.NewEncoder(w).Encode(map[string]any{"choices": []any{map[string]any{"message": map[string]any{"content": repaired}}}})
			}))
			defer peer.Close()
			name, key := "sql-test", "test"
			model := models.NewChatModel(models.NewOpenAIModel(map[string]string{"default": peer.URL}, models.URLSuffix{Chat: "chat"}), &name, &models.APIConfig{APIKey: &key, Context: t.Context()})
			run := func(scope []string) (map[string]any, error) {
				return pipeline.useSQL(t.Context(), &entity.Chat{TenantID: "dialog-owner"}, []*entity.Knowledgebase{kb}, "How many rows are in the table?", model, map[string]any{"cost": "cost"}, quote, scope)
			}
			if out, err := run([]string{}); err != nil || out != nil || calls != 0 {
				t.Fatalf("empty scope attempted retrieval: %v, %v, %d", out, err, calls)
			}
			if out, err := run([]string{"invalid"}); err == nil || out != nil || calls != 0 {
				t.Fatalf("invalid scope attempted retrieval: %v, %v, %d", out, err, calls)
			}
			out, err := run([]string{doc})
			if err != nil || out == nil {
				t.Fatal(out, err)
			}
			ref := out["reference"].(map[string]any)
			if !quote {
				if calls != 2 || len(ref) != 0 || strings.Contains(out["answer"].(string), "Source") {
					t.Fatal("references disabled", calls, out)
				}
				return
			}
			chunks := ref["chunks"].([]map[string]any)
			if calls != 3 || len(chunks) != 1 || chunks[0]["document_id"] != doc {
				t.Fatal("missing scoped citations", calls, ref)
			}
		})
	}
}

func TestChatCitationNamesActualSources(t *testing.T) {
	chunks := []SourcedChunk{{ID: "manual"}, {ID: "12"}}
	clean, refs := cleanAnswerCitations("See ##0$$ 【ID：۱۲】 [ID:91] (ID: ٤)", chunks, true)
	if clean != "See [ID:manual] [ID:12]  " || len(refs) != 2 || refs[0].ID != "manual" || refs[1].ID != "12" {
		t.Fatal(clean, refs)
	}
}

func TestFigureCitationAliases(t *testing.T) {
	row := map[string]any{"chunk_id": "figure-1", "doc_id": "doc", "docnm_kwd": "report.pdf", "kb_id": "kb", "img_id": "picture", "position_int": []any{[]any{1, 2, 3, 4, 5}}, "doc_type_kwd": "image", "content_with_weight": "Figure 1"}
	chunks, err := NewSourcedChunks([]map[string]any{row})
	if err != nil || len(chunks) != 1 {
		t.Fatal(chunks, err)
	}
	for _, formatted := range [][]map[string]any{ChunksFormat(chunks), formatReferenceChunks(map[string]any{"chunks": []any{row}})} {
		got := formatted[0]
		if got["id"] != "figure-1" || got["document_id"] != "doc" || got["dataset_id"] != "kb" || got["image_id"] != "picture" || got["doc_type"] != "image" || got["positions"] == nil || got["img_id"] != nil {
			t.Fatal(got)
		}
	}
}

func TestEmptyRetrievalAnswerStream(t *testing.T) {
	frame := AnswerFrame{Answer: "<abc> & &lt; 二 < 三\n<b title=\"a > b\">none</b>", Reference: map[string]any{"chunks": []any{}}}
	var state ThinkStreamState
	var answer strings.Builder
	consume := func(f AnswerFrame) error {
		for _, part := range NextThinkDelta(&state, f, 1) {
			answer.WriteString(part.Value)
		}
		return nil
	}
	calls := 0
	if err := sendEmptyRetrievalAnswer(t.Context(), frame, func(f AnswerFrame) error {
		calls++
		if f.Answer != frame.Answer || len(f.Reference) != 0 {
			t.Fatal("expected text before references")
		}
		return consume(f)
	}); err != nil {
		t.Fatal(err)
	}
	if err := consume(frame); err != nil {
		t.Fatal(err)
	}
	for _, part := range FlushRemaining(&state) {
		answer.WriteString(part.Value)
	}
	if calls != 1 || answer.String() != frame.Answer || len(frame.Reference) != 1 {
		t.Fatalf("calls=%d text=%q", calls, answer.String())
	}
	if err := sendEmptyRetrievalAnswer(t.Context(), frame, func(AnswerFrame) error { return context.Canceled }); err != context.Canceled {
		t.Fatal("sender failure dropped")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := sendEmptyRetrievalAnswer(ctx, frame, func(AnswerFrame) error { t.Fatal("sent after cancellation"); return nil }); err != context.Canceled {
		t.Fatal("cancel dropped")
	}
}

func TestChatAttachmentTemplateBoundary(t *testing.T) {
	service := ChatPipelineService{}
	dialog := &entity.Chat{PromptConfig: entity.JSONMap{"system": "Use {knowledge} about {topic}", "parameters": []any{map[string]any{"key": "topic"}}}}
	original := "text {knowledge} {topic}"
	messages := []map[string]any{{"role": "user", "content": "ask", "files": []any{original}}}
	got, err := service.completionKnowledge(t.Context(), "owner", dialog, messages, map[string]any{"knowledge": "retrieved", "topic": "budget"}, nil)
	if err != nil || len(got.history) != 2 || got.history[0].Content != "Use retrieved about budget\n"+original || got.history[1].Content != "ask" {
		t.Fatal(got, err)
	}
	delete(messages[0], "files")
	next, err := service.completionKnowledge(t.Context(), "owner", dialog, messages, map[string]any{"knowledge": "next", "topic": "travel"}, nil)
	if err != nil || next.history[0].Content != "Use next about travel" {
		t.Fatal("attachment leaked across turns", err)
	}
}

func TestChatAttachmentImageUsesValidModelContent(t *testing.T) {
	service := ChatPipelineService{}
	dialog := &entity.Chat{PromptConfig: entity.JSONMap{"system": "Use {knowledge}"}}
	const image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXioAAAAASUVORK5CYII="
	messages := []map[string]any{{"role": "user", "content": "ask", "files": []any{"note {knowledge}", image}}}
	got, err := service.completionKnowledge(t.Context(), "owner", dialog, messages, map[string]any{"knowledge": "retrieved"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(got.history) != 2 || got.history[0].Content != "Use retrieved\nnote {knowledge}" || messages[0]["content"] != "ask" {
		t.Fatal("attachment changed history")
	}
	parts, err := models.ContentParts(got.history[1].Content)
	if err != nil || len(parts) != 2 || parts[0]["text"] != "ask" || parts[1]["image_url"].(map[string]any)["url"] != image {
		t.Fatal("invalid image content", err)
	}
}

func TestPromptDateReservedOnCreate(t *testing.T) {
	date := map[string]any{"key": "date", "optional": true}
	topic := map[string]any{"key": "topic", "optional": false}
	explicit := map[string]any{"key": "date", "optional": false, "label": "Server date"}
	for _, tc := range []struct{ kb, params, want []any }{
		{nil, []any{}, []any{date}},
		{[]any{"dataset"}, []any{}, []any{map[string]any{"key": "knowledge", "optional": false}, date}},
		{nil, []any{topic}, []any{topic, date}},
		{nil, []any{topic, explicit}, []any{topic, explicit}},
	} {
		req := map[string]any{"kb_ids": tc.kb, "prompt_config": map[string]any{"parameters": tc.params, "system": "{knowledge} / {date}"}}
		applyCreatePromptDefaults(req)
		applyCreatePromptDefaults(req)
		if got := req["prompt_config"].(map[string]any)["parameters"]; !reflect.DeepEqual(got, tc.want) {
			t.Fatalf("date parameter %v; want %v", got, tc.want)
		}
	}
}

func TestPromptDateFromServerOnly(t *testing.T) {
	service := &ChatPipelineService{}
	const template = "Now {date} / {date}: {knowledge} {topic}"
	for _, parameters := range []any{[]any{map[string]any{"key": "topic"}}, []any{map[string]any{"key": "topic"}, map[string]any{"key": "date", "optional": false}}} {
		dialog := &entity.Chat{PromptConfig: entity.JSONMap{"system": template, "parameters": parameters}}
		config := map[string]any{"knowledge": "block {date}", "topic": "value {date}", "date": "forged"}
		messages := []map[string]any{{"role": "user", "content": "Ask {date}"}}
		before := time.Now().UTC().Truncate(time.Second)
		result, err := service.completionKnowledge(t.Context(), "owner", dialog, messages, config, nil)
		if err != nil || len(result.history) != 2 {
			t.Fatalf("date rendering: %v", err)
		}
		rendered := fmt.Sprint(result.history[0].Content)
		if len(rendered) < 23 {
			t.Fatalf("missing server date %q", rendered)
		}
		stamp := rendered[4:23]
		when, err := time.Parse(time.DateTime, stamp)
		if err != nil || when.Before(before) || when.After(time.Now().UTC()) || rendered != "Now "+stamp+" / "+stamp+": block {date} value {date}" || result.history[1].Content != "Ask {date}" || dialog.PromptConfig["system"] != template || config["date"] != "forged" {
			t.Fatalf("date rendered outside system template: %q", rendered)
		}
	}
}

func TestSpeechSkipsEmptyAnswersBeforeModelResolution(t *testing.T) {
	var pipeline ChatPipelineService
	dialog := &entity.Chat{PromptConfig: map[string]any{"tts": true}}
	for _, answer := range []string{"", " \n", "<b></b><br/>", "<think>private</think>🙂"} {
		got, err := pipeline.attachSpeech(t.Context(), dialog, AnswerFrame{Answer: answer})
		if err != nil || got.Answer != answer || len(got.Audio) != 0 {
			t.Fatal(got, err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := pipeline.attachSpeech(ctx, dialog, AnswerFrame{Answer: "text"}); err != context.Canceled {
		t.Fatal(err)
	}
}

func TestChatPipelineVisionOnlyRegistration(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	const id = "ae141516171819102122232425262728"
	manager, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	fixture := registeredModelServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Model       string   `json:"model"`
			Temperature *float64 `json:"temperature"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Model != "vision-only" || r.Header.Get("Authorization") != "Bearer fixture" || req.Temperature == nil || *req.Temperature != 0 {
			t.Error("wrong registration or settings")
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"choices":[{"message":{"content":"vision result"}}]}`)
	}))
	manager.FindProvider("OpenAI").URL["fixture"] = fixture.URL
	if err := db.Model(&entity.TenantModelInstance{}).Where("id = ?", "instance").Update("extra", `{"region":"fixture"}`).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.TenantModel{ID: id, ProviderID: "provider", InstanceID: "instance", ModelName: "vision-only", ModelType: int(entity.ModelTypeImage2Text), Status: "active", Extra: `{"max_tokens":4096}`}).Error; err != nil {
		t.Fatal(err)
	}
	provider := NewModelProviderServiceWithCatalog(manager, nil)
	svc := &ChatPipelineService{modelProviderService: provider}
	model := id
	dialog := &entity.Chat{TenantID: "user-1", LLMID: id, TenantLLMID: &model, LLMSetting: entity.JSONMap{"temperature": 0.0, "model_type": "vision"}}
	answer, err := svc.AsyncChat(t.Context(), "user-1", dialog, []map[string]any{{"role": "user", "content": "describe"}}, map[string]any{}, nil)
	if err != nil || answer.Answer != "vision result" {
		t.Fatalf("vision-only registration: %v %q", err, answer.Answer)
	}
	if _, err := provider.GetChatModelByIDWithContext(t.Context(), "user-1", id); err == nil {
		t.Fatal("unrelated text-only bindings widened")
	}
	if err := db.Model(&entity.TenantModel{}).Where("id = ?", id).Update("status", "inactive").Error; err != nil {
		t.Fatal(err)
	}
	if _, err := svc.completionModel(t.Context(), dialog); err == nil {
		t.Fatal("inactive registration allowed")
	}
}
