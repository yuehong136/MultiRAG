package canvas

import (
	"testing"
)

func TestArticleSearchCompiledCanvas(t *testing.T) {
	for _, name := range []string{"Wikipedia", "PubMed", "ArXiv", "GitHub", "SearXNG"} {
		t.Run(name, func(t *testing.T) {
			graph := &Canvas{Version: 1, Components: map[string]CanvasComponent{
				"begin":  {Obj: CanvasComponentObj{ComponentName: "Begin"}, Downstream: []string{"search"}},
				"search": {Obj: CanvasComponentObj{ComponentName: name, Params: map[string]any{"top_n": 2}}, Upstream: []string{"begin"}},
			}}
			cc, err := Compile(t.Context(), graph)
			if err != nil {
				t.Fatal(err)
			}
			state := NewCanvasState("search-run", "search-task")
			if _, err := cc.Workflow.Invoke(WithState(t.Context(), state), map[string]any{"query": " "}); err != nil {
				t.Fatal(err)
			}
			if text, err := state.GetVar("search@formalized_content"); err != nil || text != "" {
				t.Fatalf("content=%v err=%v", text, err)
			}
			value, err := state.GetVar("search@json")
			if rows, ok := value.([]any); err != nil || !ok || len(rows) != 0 {
				t.Fatalf("results=%v err=%v", value, err)
			}
			for _, bad := range []any{0, 1.5, "many"} {
				graph.Components["search"].Obj.Params["top_n"] = bad
				if _, err := Compile(t.Context(), graph); err == nil {
					t.Fatalf("accepted invalid top_n %v", bad)
				}
			}
		})
	}
}
