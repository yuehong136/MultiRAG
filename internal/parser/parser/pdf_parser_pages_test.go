package parser

import (
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

func TestConfigurePDFPageSelection(t *testing.T) {
	p := NewPDFParser()
	p.ConfigureFromSetup(map[string]any{"pages": []any{[]any{4, 4}, []any{1, 2}, []any{2, 2}}, "flatten_media_to_text": true})
	if !reflect.DeepEqual(p.Pages, [][]int{{1, 2}, {4, 4}}) || !p.FlattenMediaToText {
		t.Fatal(p.Pages)
	}
	p.ConfigureFromSetup(map[string]any{"pages": []any{[]any{0, 1}}})
	if res := p.ParseWithResult(t.Context(), "invalid.pdf", nil); res.Err == nil || !strings.Contains(res.Err.Error(), "pages") {
		t.Fatal(res.Err)
	}
	p.ConfigureFromSetup(nil)
	if p.Pages != nil || p.pagesErr != nil {
		t.Fatal("stale selection retained")
	}
	p.ConfigureFromSetup(map[string]any{"pages": [][]int{{3, 3}}})
	p.ConfigureFromSetup(map[string]any{"parse_method": "DeepDOC"})
	if p.Pages != nil {
		t.Fatal("old document selection leaked")
	}
}

func TestCustomPageRangesBlockRemotePDFTransfer(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { calls.Add(1) }))
	defer server.Close()
	p := NewPDFParser()
	p.ConfigureFromSetup(map[string]any{"pages": [][]int{{1, 2}}, "parse_method": "mineru", "mineru_apiserver": server.URL})
	res := p.ParseWithResult(t.Context(), "private.pdf", []byte("private bytes"))
	if res.Err == nil || !strings.Contains(res.Err.Error(), "pages") || calls.Load() != 0 {
		t.Fatal(res.Err, calls.Load())
	}
}
