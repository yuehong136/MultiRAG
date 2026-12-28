package component

import "testing"

func TestAgent_GoogleToolDSLParamsLoading(t *testing.T) {
	c := NewAgentComponent(AgentParam{
		ModelID:   "stub",
		MaxRounds: 1,
		Tools:     []string{"google"},
		ToolParams: map[string]map[string]any{
			"google": {
				"api_key":  "KEY",
				"country":  "us",
				"language": "en",
			},
		},
	})
	form := c.GetInputForm()
	googleForm, ok := form["google"].(map[string]any)
	if !ok {
		t.Fatalf("GetInputForm missing google tool form: %+v", form)
	}
	if _, ok := googleForm["q"]; !ok {
		t.Fatalf("google tool form missing q: %+v", googleForm)
	}

	if _, err := buildAgentTools(t.Context(), c.param); err != nil {
		t.Fatalf("buildAgentTools with google params: %v", err)
	}
}

func TestAgentSearchFormsAndNodeParams(t *testing.T) {
	c := NewAgentComponent(AgentParam{
		ModelID: "stub", Tools: []string{"duckduckgo", "google_scholar_search", "QueritSearch"},
		ToolParams: map[string]map[string]any{
			"queritsearch":          {"count": 2, "site_include": []any{"example.org"}},
			"duckduckgo":            {"channel": "news", "top_n": 8},
			"google_scholar_search": {"patents": false, "year_low": 2020, "year_high": 2021, "top_n": 5, "sort_by": "date"},
		}})
	if _, err := buildAgentTools(t.Context(), c.param); err != nil {
		t.Fatal(err)
	}
	forms := c.GetInputForm()
	for _, name := range []string{"duckduckgo", "google_scholar", "querit_search"} {
		f, ok := forms[name].(map[string]any)
		if !ok || f["query"] == nil || name == "duckduckgo" && f["channel"] == nil {
			t.Fatalf("bad form for %s: %#v", name, f)
		}
	}
}
