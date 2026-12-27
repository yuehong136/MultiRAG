package component

import (
	"context"
	"encoding/json"
	"io"
	agenttool "multirag/internal/agent/tool"
	"net/http"
	"strings"
	"testing"
)

func TestTavilySearch_RegisteredRealComponentWithInputForm(t *testing.T) {
	c, err := New("TavilySearch", nil)
	if err != nil {
		t.Fatalf("New(TavilySearch): %v", err)
	}
	if _, ok := c.(*ToolBackedComponent); !ok {
		t.Fatalf("New(TavilySearch) returned %T, want *ToolBackedComponent", c)
	}
	formGetter, ok := c.(interface{ GetInputForm() map[string]any })
	if !ok {
		t.Fatal("TavilySearch component does not expose GetInputForm")
	}
	form := formGetter.GetInputForm()
	query, ok := form["query"].(map[string]any)
	if !ok {
		t.Fatalf("GetInputForm()[query] has type %T, want map", form["query"])
	}
	if query["type"] != "line" || query["name"] != "Query" {
		t.Fatalf("GetInputForm()[query] = %#v, want Query line input", query)
	}
}

func TestTavilyExtract_RegisteredWithInputForm(t *testing.T) {
	c, err := New("TavilyExtract", nil)
	if err != nil {
		t.Fatalf("New(TavilyExtract): %v", err)
	}
	if _, ok := c.(*ToolBackedComponent); !ok {
		t.Fatalf("New(TavilyExtract) returned %T, want *ToolBackedComponent", c)
	}
	formGetter, ok := c.(interface{ GetInputForm() map[string]any })
	if !ok {
		t.Fatal("TavilyExtract component does not expose GetInputForm")
	}
	form := formGetter.GetInputForm()
	urls, ok := form["urls"].(map[string]any)
	if !ok {
		t.Fatalf("GetInputForm()[urls] has type %T, want map", form["urls"])
	}
	if urls["type"] != "line" || urls["name"] != "URLs" {
		t.Fatalf("GetInputForm()[urls] = %#v, want URLs line input", urls)
	}
}

func TestTavilySearch_StoresAPIKeyAndInjectsWhenInputOmitsIt(t *testing.T) {
	c, err := New("TavilySearch", map[string]any{"api_key": "tvly-stored"})
	if err != nil {
		t.Fatalf("New(TavilySearch): %v", err)
	}
	tc, ok := c.(*ToolBackedComponent)
	if !ok {
		t.Fatalf("New(TavilySearch) returned %T, want *ToolBackedComponent", c)
	}
	if _, ok := tc.params["api_key"]; ok {
		t.Fatal("credential leaked to invocation fields")
	}

	inputs := map[string]any{"query": ""}
	if _, err := tc.Invoke(context.Background(), nil, inputs); err != nil {
		t.Fatalf("Invoke with empty query errored: %v", err)
	}
	if _, present := inputs["api_key"]; present {
		t.Fatal("stored credential leaked into caller inputs")
	}
}

func TestTavilySearch_DoesNotOverrideCallerAPIKey(t *testing.T) {
	c, err := New("TavilySearch", map[string]any{"api_key": "tvly-stored"})
	if err != nil {
		t.Fatalf("New(TavilySearch): %v", err)
	}
	tc := c.(*ToolBackedComponent)

	inputs := map[string]any{"query": "", "api_key": "tvly-call"}
	if _, err := tc.Invoke(context.Background(), nil, inputs); err != nil {
		t.Fatalf("Invoke with empty query errored: %v", err)
	}
	if got := inputs["api_key"]; got != "tvly-call" {
		t.Fatalf("api_key = %v, want caller key", got)
	}
}

func TestTavilyExtract_StoresAPIKey(t *testing.T) {
	c, err := New("TavilyExtract", map[string]any{"api_key": "tvly-extract"})
	if err != nil {
		t.Fatalf("New(TavilyExtract): %v", err)
	}
	tc, ok := c.(*ToolBackedComponent)
	if !ok {
		t.Fatalf("New(TavilyExtract) returned %T, want *ToolBackedComponent", c)
	}
	if _, ok := tc.params["api_key"]; ok {
		t.Fatal("credential leaked to invocation fields")
	}
}

func TestTavilyAndBGPTCanvasCredentialsAndOutput(t *testing.T) {
	for _, name := range []string{"TavilySearch", "TavilyExtract", "BGPT"} {
		t.Run(name, func(t *testing.T) {
			component, err := New(name, map[string]any{"api_key": "private-node"})
			if err != nil {
				t.Fatal(err)
			}
			calls := 0
			helper := agenttool.NewHTTPHelper().WithClient(&http.Client{Transport: quoteTransport(func(req *http.Request) (*http.Response, error) {
				calls++
				want := "private-node"
				if calls == 2 {
					want = "private-call"
				}
				var body map[string]any
				if req.Method != "POST" || json.NewDecoder(req.Body).Decode(&body) != nil || body["state"] != nil {
					t.Fatal("bad request")
				}
				if name == "BGPT" {
					if req.URL.Host != "bgpt.pro" || body["api_key"] != want {
						t.Fatal("invalid BGPT credential")
					}
				} else {
					if req.URL.Host != "api.tavily.com" || body["api_key"] != nil || req.Header.Get("Authorization") != "Bearer "+want {
						t.Fatal("invalid Tavily credential")
					}
					if name == "TavilySearch" && (req.URL.Path != "/search" || body["query"] != "test" || body["max_results"] != float64(6) || body["topic"] != "general") {
						t.Fatal("invalid search defaults", body)
					}
					if name == "TavilyExtract" && (req.URL.Path != "/extract" || body["format"] != "markdown" || body["extract_depth"] != "basic" || len(body["urls"].([]any)) != 2) {
						t.Fatal("invalid extract defaults", body)
					}
				}
				return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"results":[{"url":"https://example.org","title":"Document","content":"summary","raw_content":"full","abstract":"abstract"}]}`))}, nil
			})})
			c := component.(*ToolBackedComponent)
			switch name {
			case "TavilySearch":
				c.tool = agenttool.NewTavilyToolWith(helper).WithAPIKey("private-node")
			case "TavilyExtract":
				c.tool = agenttool.NewTavilyExtractToolWith(helper).WithAPIKey("private-node")
			case "BGPT":
				c.tool = agenttool.NewBGPTToolWith(helper).WithAPIKey("private-node")
			default:
				t.Fatal("unexpected component")
			}
			for _, override := range []bool{false, true, false} {
				inputs := map[string]any{"query": "test", "urls": " https://a.example , https://b.example ", "state": map[string]any{"other": "private-state"}}
				if override {
					inputs["api_key"] = "private-call"
				}
				ch, err := component.Stream(t.Context(), nil, inputs)
				if err != nil || ch == nil {
					t.Fatal(err)
				}
				result := <-ch
				if _, open := <-ch; open {
					t.Fatal("stream did not close")
				}
				if !override && inputs["api_key"] != nil {
					t.Fatal("credential leaked to caller inputs")
				}
				raw, err := json.Marshal(result)
				if err != nil || strings.Contains(string(raw), "private-") || len(result["json"].([]any)) != 1 {
					t.Fatal("invalid result or leaked credential")
				}
				if name == "TavilySearch" && result["formalized_content"] != "\nID: 237\n├── Title: Document\n├── URL: https://example.org\n└── Content:\nfull" {
					t.Fatal("missing rendered evidence", result)
				}
			}
			if calls != 3 {
				t.Fatal("HTTP calls", calls)
			}
		})
	}
}
