package tool

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

func TestBuildByNameArticleSearchTopN(t *testing.T) {
	for name, defaultN := range map[string]int{"wikipedia": defaultWikipediaTopN, "wikipedia_search": defaultWikipediaTopN, "arxiv": defaultArxivTopN} {
		t.Run(name, func(t *testing.T) {
			// A failed integer conversion can still return a positive truncated value.
			for _, bad := range []any{1.5, int64(1 << 31), json.Number("2147483648"), json.Number("1.5"), 0, -1, true, "2", nil} {
				if _, err := BuildByName(name, map[string]any{"top_n": bad}); err == nil || !strings.Contains(err.Error(), "top_n") {
					t.Errorf("top_n=%#v: got %v, want a top_n error", bad, err)
				}
			}
			for _, tc := range []struct {
				params map[string]any
				want   int
			}{
				{nil, defaultN},
				{map[string]any{"top_n": 2.0}, 2},
				{map[string]any{"top_n": json.Number("3")}, 3},
			} {
				search, err := BuildByName(name, tc.params)
				if err != nil {
					t.Fatal(err)
				}
				var got int
				switch tool := search.(type) {
				case *WikipediaTool:
					got = tool.topN
				case *ArxivTool:
					got = tool.defaults.TopN
				default:
					t.Fatalf("unexpected search tool %T", search)
				}
				if got != tc.want {
					t.Errorf("params=%v: got top_n %d, want %d", tc.params, got, tc.want)
				}
			}
		})
	}
}

func TestBuildAll_KnownTools(t *testing.T) {
	tools, err := BuildAll([]string{"arxiv", "wikipedia"}, nil)
	if err != nil {
		t.Fatalf("BuildAll: %v", err)
	}
	if len(tools) != 2 {
		t.Fatalf("len(tools) = %d, want 2", len(tools))
	}
	info0, err := tools[0].Info(context.Background())
	if err != nil {
		t.Fatalf("tools[0].Info: %v", err)
	}
	if info0.Name != "arxiv" {
		t.Errorf("tools[0].Info().Name = %q, want arxiv", info0.Name)
	}
	info1, err := tools[1].Info(context.Background())
	if err != nil {
		t.Fatalf("tools[1].Info: %v", err)
	}
	if info1.Name != "wikipedia_search" {
		t.Errorf("tools[1].Info().Name = %q, want wikipedia_search", info1.Name)
	}
}

func TestBuildAll_UnknownTool(t *testing.T) {
	_, err := BuildAll([]string{"does_not_exist"}, nil)
	if err == nil {
		t.Fatal("expected error for unknown tool")
	}
	if !strings.Contains(err.Error(), `unsupported tool "does_not_exist"`) {
		t.Fatalf("err = %q, want unsupported tool message", err.Error())
	}
}

func TestBuildByNameTavilyCanvasComponentNames(t *testing.T) {
	for _, name := range []string{"TavilySearch", " tavilySEARCH ", "tavily"} {
		built, err := BuildByName(name, nil)
		if _, ok := built.(*TavilyTool); err != nil || !ok {
			t.Errorf("BuildByName(%q) = %T, %v; want search", name, built, err)
		}
	}
	for _, name := range []string{"TavilyExtract", " TAVILYextract ", "tavily_extract"} {
		built, err := BuildByName(name, nil)
		if _, ok := built.(*TavilyExtractTool); err != nil || !ok {
			t.Errorf("BuildByName(%q) = %T, %v; want extract", name, built, err)
		}
	}
}

func TestBuildAllTavilyCanvasSettings(t *testing.T) {
	tools, err := BuildAll([]string{"TavilySearch", "TavilyExtract"}, map[string]map[string]any{
		"TavilySearch":  {"max_results": 7},
		"tavilyextract": {"format": "text"},
	})
	if err != nil || len(tools) != 2 {
		t.Fatalf("BuildAll: %d tools, %v", len(tools), err)
	}
	if search, ok := tools[0].(*TavilyTool); !ok || search.defaults.MaxResults != 7 {
		t.Error("search did not receive its canvas settings")
	}
	if extract, ok := tools[1].(*TavilyExtractTool); !ok || extract.defaults.Format != "text" {
		t.Error("extract did not receive its canvas settings")
	}
}

func TestBuildAll_AllRegisteredTools(t *testing.T) {
	// Build the tools that do not require a live service binding.
	names := []string{
		"akshare", "arxiv", "crawler", "web_crawler", "deepl", "duckduckgo",
		"email", "github", "google", "google_scholar", "google_scholar_search", "keenable", "pubmed",
		"qweather", "querit", "querit_search", "queritsearch", "searxng", "tavily", "tavily_extract", "tushare",
		"wikipedia", "wikipedia_search", "yahoo_finance", "execute_sql",
	}
	params := map[string]map[string]any{
		"execute_sql": {
			"db_type":     "mysql",
			"host":        "127.0.0.1",
			"port":        3306,
			"database":    "demo",
			"username":    "u",
			"password":    "p",
			"max_records": 10,
		},
		"exesql": {
			"db_type":     "mysql",
			"host":        "127.0.0.1",
			"port":        3306,
			"database":    "demo",
			"username":    "u",
			"password":    "p",
			"max_records": 10,
		},
		"keenable": {
			"api_key": "key-test",
		},
	}
	tools, err := BuildAll(names, params)
	if err != nil {
		t.Fatalf("BuildAll(all registered): %v", err)
	}
	if len(tools) != len(names) {
		t.Fatalf("len(tools) = %d, want %d", len(tools), len(names))
	}
}

func TestBuildAll_ExeSQLRequiresNodeParams(t *testing.T) {
	_, err := BuildAll([]string{"execute_sql"}, nil)
	if err == nil {
		t.Fatal("expected execute_sql config error")
	}
	if !strings.Contains(err.Error(), "execute_sql requires node-level params") {
		t.Fatalf("err = %q, want execute_sql config error", err.Error())
	}
}

// TestToolRegistry_SchemasAreComplete sweeps every name the public
// registry advertises (including the execute_sql/exesql and
// retrieval/search_my_dateset alias pairs), builds the tool, and
// asserts that its Info() returns a complete schema — non-empty
// Name and Desc, non-nil ParamsOneOf, and a consistent canonical
// name across alias entries. Catches drift like "tool renamed but
// registry not updated", "param added but schema not updated",
// "tool registered with empty description", and "alias points to
// the wrong canonical name".
func TestToolRegistry_SchemasAreComplete(t *testing.T) {
	t.Parallel()

	// Both crawler aliases must expose the same model-facing name.
	names := []string{
		"akshare", "arxiv", "crawler", "web_crawler", "deepl", "duckduckgo",
		"email", "execute_sql", "exesql", "github", "google",
		"google_scholar", "google_scholar_search", "keenable", "pubmed", "qweather",
		"querit", "querit_search", "queritsearch", "searxng", "tavily", "tavily_extract", "tushare",
		"wikipedia", "wikipedia_search", "yahoo_finance",
	}
	params := map[string]map[string]any{
		"execute_sql": {
			"db_type":     "mysql",
			"host":        "127.0.0.1",
			"port":        3306,
			"database":    "demo",
			"username":    "u",
			"password":    "p",
			"max_records": 10,
		},
		"exesql": {
			"db_type":     "mysql",
			"host":        "127.0.0.1",
			"port":        3306,
			"database":    "demo",
			"username":    "u",
			"password":    "p",
			"max_records": 10,
		},
	}
	tools, err := BuildAll(names, params)
	if err != nil {
		t.Fatalf("BuildAll(%d names): %v", len(names), err)
	}
	if len(tools) != len(names) {
		t.Fatalf("BuildAll returned %d tools for %d names", len(tools), len(names))
	}

	// Schema-level checks per entry.
	for i, name := range names {
		info, err := tools[i].Info(context.Background())
		if err != nil {
			t.Errorf("tools[%d] (registry name %q).Info: %v", i, name, err)
			continue
		}
		if info.Name == "" {
			t.Errorf("tools[%d] (registry name %q).Info().Name is empty", i, name)
		}
		if info.Desc == "" {
			t.Errorf("tools[%d] (registry name %q).Info().Desc is empty", i, name)
		}
		if info.ParamsOneOf == nil {
			t.Errorf("tools[%d] (registry name %q).Info().ParamsOneOf is nil", i, name)
		}
	}

	// Alias consistency: execute_sql and exesql must surface the
	// same canonical Info().Name; same for retrieval/search_my_dataset/
	// search_my_dateset and crawler/web_crawler. A bug here would mean
	// an alias was accidentally pointed at a different tool.
	canonicalByAlias := map[string]string{
		"wikipedia": "wikipedia_search", "wikipedia_search": "wikipedia_search",
		"google_scholar": "google_scholar", "google_scholar_search": "google_scholar",
		"execute_sql":       "execute_sql",
		"exesql":            "execute_sql",
		"retrieval":         "search_my_dateset",
		"search_my_dataset": "search_my_dateset",
		"search_my_dateset": "search_my_dateset",
		"crawler":           "web_crawler",
		"web_crawler":       "web_crawler",
	}
	for _, name := range names {
		canonical, ok := canonicalByAlias[name]
		if !ok {
			continue
		}
		idx := indexOf(names, name)
		info, err := tools[idx].Info(context.Background())
		if err != nil {
			continue
		}
		if info.Name != canonical {
			t.Errorf("registry name %q: Info().Name = %q, want %q (alias must surface canonical name)",
				name, info.Name, canonical)
		}
	}
}

// indexOf returns the index of s in xs, or -1 if not present.
// Tiny helper to keep the alias loop above free of a slice lookup
// closure; the test's names slice is <30 items so linear scan is
// fine.
func indexOf(xs []string, s string) int {
	for i, x := range xs {
		if x == s {
			return i
		}
	}
	return -1
}

func TestUnavailableToolsFailBeforeExecution(t *testing.T) {
	for name := range unavailableTools {
		if _, err := BuildByName(name, nil); !errors.Is(err, ErrToolUnavailable) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestBuildAll_KeenableRejectsEmptyNodeAPIKey(t *testing.T) {
	_, err := BuildAll([]string{"keenable"}, map[string]map[string]any{
		"keenable": {"api_key": ""},
	})
	if err == nil {
		t.Fatal("expected keenable config error")
	}
	if !strings.Contains(err.Error(), "requires non-empty string node-level param api_key") {
		t.Fatalf("err = %q, want keenable api_key validation error", err.Error())
	}
}

func TestBuildByName_QueritAliases(t *testing.T) {
	for _, name := range []string{"querit", "querit_search", "queritsearch", "QueritSearch"} {
		built, err := BuildByName(name, map[string]any{
			"api_key":          "stored-key",
			"count":            float64(8),
			"chunks_per_doc":   float64(2),
			"site_include":     []any{"example.com"},
			"site_exclude":     []string{"blocked.example"},
			"time_range":       "d7",
			"country_include":  []any{"CN"},
			"language_include": []any{"zh"},
			"outputs":          map[string]any{"json": map[string]any{}},
		})
		if err != nil {
			t.Fatalf("BuildByName(%q): %v", name, err)
		}
		querit, ok := built.(*QueritTool)
		if !ok {
			t.Fatalf("BuildByName(%q) returned %T, want *QueritTool", name, built)
		}
		if querit.defaults.Count != 8 || querit.defaults.ChunksPerDoc == nil || *querit.defaults.ChunksPerDoc != 2 || len(querit.defaults.SiteInclude) != 1 {
			t.Fatalf("BuildByName(%q) defaults = %#v", name, querit.defaults)
		}
		info, infoErr := built.Info(context.Background())
		if infoErr != nil || info.Name != "querit_search" {
			t.Fatalf("BuildByName(%q).Info() = %#v, %v", name, info, infoErr)
		}
	}
}

func TestBuildCanvasCanonicalSettings(t *testing.T) {
	for _, test := range []struct{ component, key, model string }{
		{"CodeExec", "code_exec", "execute_code"}, {"GoogleScholar", "google_scholar", "google_scholar"}, {"KeenableSearch", "keenable", "keenable"},
		{"QueritSearch", "querit_search", "querit_search"}, {"TavilyExtract", "tavily_extract", "tavily_extract"}, {"TavilySearch", "tavily", "tavily"}, {"YahooFinance", "yahoo_finance", "yahoo_finance"},
	} {
		t.Run(test.component, func(t *testing.T) {
			config := map[string]any{}
			if test.key == "keenable" {
				config["api_key"] = "fixture"
			}
			name := " " + strings.ToUpper(test.component) + "  "
			if RegistryKey(name) != test.key {
				t.Fatal("wrong registry key")
			}
			direct, err := BuildByName(name, config)
			if err != nil {
				t.Fatal(err)
			}
			batch, err := BuildAll([]string{name}, map[string]map[string]any{
				test.key: config, strings.ToLower(test.component): {"unknown": true}, name: {"invalid": 1},
			})
			if err != nil || len(batch) != 1 {
				t.Fatalf("batch: %v", err)
			}
			for _, built := range append(batch, direct) {
				info, err := built.Info(t.Context())
				if err != nil || info.Name != test.model {
					t.Fatalf("unexpected model schema %v %v", info, err)
				}
			}
		})
	}
	if _, err := BuildAll([]string{"GoogleScholar"}, map[string]map[string]any{"google_scholar": {"top_n": "bad"}, "googlescholar": {"top_n": 5}}); err == nil {
		t.Fatal("invalid canonical setting accepted")
	}
	tools, err := BuildAll([]string{"GoogleScholar", "google_scholar"}, map[string]map[string]any{"google_scholar": {"top_n": 7}, "googlescholar": {"top_n": 5}})
	if err != nil || tools[0].(*GoogleScholarTool).defaults.TopN != 5 || tools[1].(*GoogleScholarTool).defaults.TopN != 7 {
		t.Fatalf("aliased instances shared settings: %v", err)
	}
}
