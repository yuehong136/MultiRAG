package cli

import (
	"fmt"
	"net/http"
	"reflect"
	"sync/atomic"
	"testing"
)

func TestSearchFilesPassesNumberAsLimit(t *testing.T) {
	var pages atomic.Int32
	client := batchTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/api/v1/files" || r.Header.Get("Authorization") != "Bearer owned-batch-credential" {
			t.Errorf("unexpected file request: %s %s", r.Method, r.URL)
		}
		if r.URL.RawQuery == "" {
			fmt.Fprint(w, `{"code":0,"data":{"root_id":"root"}}`)
			return
		}
		pages.Add(1)
		query := r.URL.Query()
		if query.Get("parent_id") != "root" || query.Get("page") != "1" || query.Get("page_size") != "20" {
			t.Errorf("unexpected file scope or limit: %s", r.URL.RawQuery)
		}
		fmt.Fprint(w, `{"code":0,"data":{"files":[]}}`)
	})
	app := newTestCLIWithClient(t, client)
	if err := app.selectMode("user"); err != nil {
		t.Fatal(err)
	}
	if _, err := registryCommand(t, app, "search foo files -n 20"); err != nil {
		t.Fatal(err)
	}
	if pages.Load() != 1 {
		t.Fatalf("got %d file list requests", pages.Load())
	}
}

func TestSearchDatasetScopeSyntax(t *testing.T) {
	first, err := NewParser("RETRIEVE 'AI' ON DATASETS 'test1, test2' WITH page_size 20 doc_ids ['a', 'b'];").Parse(false)
	if err != nil {
		t.Fatal(err)
	}
	alias, err := NewParser("SEARCH 'AI' ON DATASETS 'test1' 'test2' WITH size 20 doc_ids ['a', 'b'];").Parse(false)
	if err != nil || first.Type != "search_on_datasets" || first.Params["datasets"] != "test1,test2" || !reflect.DeepEqual(alias, first) {
		t.Fatalf("RETRIEVE=%+v SEARCH=%+v error=%v", first, alias, err)
	}
	opts, err := parseSearchCommandArgs([]string{"AI", "-d", "datasets/test1", "-d", "datasets/test2", "-n", "20"})
	if err != nil || opts.TopK != 20 || !reflect.DeepEqual(opts.Dirs, []string{"datasets/test1", "datasets/test2"}) {
		t.Fatalf("unexpected search scope: %+v, error=%v", opts, err)
	}
	for _, input := range []string{"AI datasets test1 test2", "AI datasets/test1 WITH top_k 2", "AI datasets/test1 -n 0", "AI -n -1"} {
		if _, err := parseSearchCommandArgs(parseFilesystemArgs(input)); err == nil {
			t.Errorf("accepted ambiguous scope or invalid limit: %q", input)
		}
	}
}
