package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
)

func TestMCPEnvelopeAndTools(t *testing.T) {
	server := NewServer(nil)
	for _, tc := range []struct{ raw, want string }{
		{`{`, `"code":-32700`}, {`[]`, `"code":-32600`}, {`{"method":"ping"}`, `"code":-32600`},
		{`{"jsonrpc":"2.0","method":"ping","id":true}`, `"code":-32600`},
		{`{"jsonrpc":"2.0","method":"ping","id":"abc"}`, `"id":"abc","result":{}`},
		{`{"jsonrpc":"2.0","method":"unknown","id":1}`, `"code":-32601`},
		{`{"jsonrpc":"2.0","method":"initialize","id":1}`, ServerName},
		{`{"jsonrpc":"2.0","method":"tools/list","id":1}`, "multirag_retrieval"},
		{`{"jsonrpc":"2.0","method":"tools/list","id":1}`, "list_datasets"},
		{`{"jsonrpc":"2.0","method":"tools/list","id":1}`, "list_chats"},
	} {
		response, ok, err := server.HandleRequest(t.Context(), []byte(tc.raw))
		if err != nil || !ok || !json.Valid(response) || !strings.Contains(string(response), tc.want) {
			t.Fatalf("input=%s response=%s err=%v", tc.raw, response, err)
		}
	}
}

func TestMCPRejectMalformedFiltersBeforeIO(t *testing.T) {
	server := NewServer(nil)
	for _, args := range []string{`"dataset_ids":null`, `"dataset_ids":"kb"`, `"dataset_ids":["valid",null]`, `"dataset_ids":[""]`, `"dataset_ids":["x"],"dataset_ids":[]`, `"document_ids":[4]`, `"page":1.2`, `"page_size":101`, `"top_k":1025`, `"keyword":"true"`, `"similarity_threshold":-1`, `"user_id":"x"`} {
		body := `{"jsonrpc":"2.0","method":"tools/call","id":1,"params":{"name":"multirag_retrieval","arguments":{"question":"q",` + args + `}}}`
		response, ok, err := server.HandleRequest(t.Context(), []byte(body))
		if err != nil || !ok || !strings.Contains(string(response), `"code":-32602`) {
			t.Fatalf("%s => %s (%v)", args, response, err)
		}
	}
}

func TestMCPRetrievalResolvesAllPagesAndFailsClosed(t *testing.T) {
	calls, searches := 0, 0
	catalog := func(ctx context.Context, user string, page, size int) ([]Entry, error) {
		calls++
		if user != "caller" || size != 100 {
			t.Fatalf("user=%q size=%d", user, size)
		}
		if page == 2 {
			return []Entry{{ID: "tail"}}, nil
		}
		entries := make([]Entry, size)
		for i := range entries {
			entries[i].ID = fmt.Sprint(i)
		}
		return entries, nil
	}
	retrieve := func(ctx context.Context, user string, r RetrievalRequest) (string, error) {
		searches++
		if user != "caller" {
			t.Fatal("wrong principal")
		}
		if r.DatasetIDs[0] == "denied" {
			return "", errors.New("private provider data")
		}
		if len(r.DatasetIDs) != 101 || r.DatasetIDs[100] != "tail" || r.Page != 1 || r.PageSize != 10 || r.TopK != 1024 || !r.ForceRefresh || r.SimilarityThreshold != 0 || r.VectorSimilarityWeight != 0.3 || r.DocumentIDs[0] != "doc" {
			t.Fatalf("%+v", r)
		}
		return "found", nil
	}
	server := NewServer(NewServiceConnector("caller", catalog, nil, retrieve))
	request := func(ctx context.Context, args string) string {
		body := `{"jsonrpc":"2.0","method":"tools/call","id":1,"params":{"name":"multirag_retrieval","arguments":{"question":"q",` + args + `}}}`
		response, ok, err := server.HandleRequest(ctx, []byte(body))
		if err != nil || !ok {
			t.Fatal(err)
		}
		return string(response)
	}
	got := request(t.Context(), `"force_refresh":true,"document_ids":["doc"],"similarity_threshold":0`)
	if !strings.Contains(got, "found") || calls != 2 || searches != 1 {
		t.Fatal(got, calls, searches)
	}
	got = request(t.Context(), `"dataset_ids":["denied"]`)
	if !strings.Contains(got, `"isError":true`) || strings.Contains(got, "private") || calls != 2 || searches != 2 {
		t.Fatal(got, calls, searches)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	got = request(ctx, `"dataset_ids":[]`)
	if !strings.Contains(got, `"isError":true`) || calls != 2 || searches != 2 {
		t.Fatal(got, calls, searches)
	}
}
