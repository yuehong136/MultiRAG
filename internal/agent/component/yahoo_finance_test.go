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
		switch req.URL.Query().Get("symbols") {
		case "AAPL":
		case "FAIL":
			status = 400
		default:
			t.Fatalf("unexpected symbols %v", req.URL)
		}
		return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(`{"quoteResponse":{"result":[{"symbol":"AAPL","regularMarketPrice":177}]}}`))}, nil
	})}
	component.tool = agenttool.NewYahooFinanceToolWith(agenttool.NewHTTPHelper().WithClient(client))
	stream, err := component.Stream(ctx, nil)
	if err != nil || stream == nil {
		t.Fatal(err)
	}
	records := (<-stream)["report"].(string)
	if _, open := <-stream; open || !strings.Contains(records, "AAPL") || !strings.Contains(records, "177") {
		t.Fatal(records)
	}
	for _, code := range []string{" ", "FAIL"} {
		result, err := component.Invoke(ctx, map[string]any{"stock_code": code})
		if err != nil || result["report"] != "" || (code == "FAIL") != (result["_ERROR"] != nil) {
			t.Fatal(result, err)
		}
	}
	if calls != 2 {
		t.Fatal(calls)
	}
}
