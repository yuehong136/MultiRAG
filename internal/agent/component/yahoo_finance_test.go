package component

import (
	"io"
	"net/http"
	"strings"
	"testing"

	"multirag/internal/agent/runtime"
	agenttool "multirag/internal/agent/tool"
)

type quoteTransport func(*http.Request) (*http.Response, error)

func (f quoteTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestYahooFinanceCanvasNode(t *testing.T) {
	node, err := New("YahooFinance", map[string]any{"stock_code": "sys.query"})
	if err != nil {
		t.Fatal(err)
	}
	component := node.(*ToolBackedComponent)
	if component.Name() != "YahooFinance" || component.Inputs()["stock_code"] == "" || component.Outputs()["report"] == "" {
		t.Fatal(component)
	}
	state := runtime.NewCanvasState("run", "task")
	state.SetSys("query", " AAPL ")
	ctx := runtime.WithState(t.Context(), state)
	calls := 0
	client := &http.Client{Transport: quoteTransport(func(req *http.Request) (*http.Response, error) {
		calls++
		status := 200
		var body string
		switch req.URL.Path {
		case "/v1/finance/search":
			switch req.URL.Query().Get("q") {
			case "AAPL", "Apple":
				body = `{"quotes":[{"symbol":"AAPL"}],"news":[{"title":"Latest"}]}`
			case "FAIL":
				status = 400
			default:
				t.Fatal("unexpected search query")
			}
		case "/v8/finance/chart/AAPL":
			body = `{"chart":{"result":[{"meta":{"regularMarketPrice":177}}]}}`
		default:
			t.Fatal("unexpected quote endpoint")
		}
		return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(body))}, nil
	})}
	component.tool = agenttool.NewYahooFinanceToolWith(agenttool.NewHTTPHelper().WithClient(client))
	stream, err := component.Stream(ctx, nil, nil)
	if err != nil || stream == nil {
		t.Fatal(err)
	}
	records := (<-stream)["report"].(string)
	if _, open := <-stream; open || !strings.Contains(records, "# Information:") || !strings.Contains(records, "| symbol | AAPL |") || !strings.Contains(records, "177") {
		t.Fatal(records)
	}
	for _, code := range []string{" ", "FAIL"} {
		result, err := component.Invoke(ctx, nil, map[string]any{"stock_code": code})
		if err != nil || result["report"] != "" || (code == "FAIL") != (result["_ERROR"] != nil) {
			t.Fatal(result, err)
		}
	}
	alias, err := New("YahooFinance", nil)
	if err != nil {
		t.Fatal(err)
	}
	alias.(*ToolBackedComponent).tool = component.tool
	result, err := alias.Invoke(ctx, nil, map[string]any{"query": "Apple", "info": false})
	if err != nil || !strings.Contains(result["report"].(string), "Latest") || strings.Contains(result["report"].(string), "177") {
		t.Fatal(result, err)
	}
	if calls != 4 {
		t.Fatal(calls)
	}
}
