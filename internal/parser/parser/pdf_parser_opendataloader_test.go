package parser

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
)

func TestPDFParser_ParseWithResult_OpenDataLoaderJSONIntegration(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/v1/convert/file" {
			http.NotFound(w, r)
			return
		}
		if got, want := r.Header.Get("Authorization"), "Bearer odl-secret"; got != want {
			t.Errorf("Authorization = %q, want %q", got, want)
			return
		}
		reader, err := r.MultipartReader()
		if err != nil {
			t.Errorf("MultipartReader: %v", err)
			return
		}
		seenFile, seenFormats := false, false
		seenHybrid := false
		seenSanitize := false
		for {
			part, err := reader.NextPart()
			if err == io.EOF {
				break
			}
			if err != nil {
				t.Errorf("NextPart: %v", err)
				return
			}
			switch part.FormName() {
			case "to_formats":
				body, _ := io.ReadAll(part)
				seenFormats = string(body) == `["json", "md"]`
			case "files":
				seenFile = part.FileName() == "sample.pdf" && part.Header.Get("Content-Type") == "application/pdf"
				body, _ := io.ReadAll(part)
				if !strings.HasPrefix(string(body), "%PDF") {
					t.Errorf("uploaded file = %q, want PDF bytes", string(body))
					return
				}
			case "hybrid":
				body, _ := io.ReadAll(part)
				seenHybrid = string(body) == "docling-fast"
			case "sanitize":
				body, _ := io.ReadAll(part)
				seenSanitize = string(body) == "true"
			}
		}
		if !seenFile || !seenFormats {
			t.Errorf("multipart files=%v formats=%v", seenFile, seenFormats)
		}
		if !seenHybrid || !seenSanitize {
			t.Errorf("multipart fields missing: hybrid=%v sanitize=%v", seenHybrid, seenSanitize)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"json_doc":{"type":"title","content":"ODL Title","children":[{"type":"paragraph","content":"ODL Body"},{"type":"table","html":"<table><tr><td>a</td></tr></table>"}]}}`))
	}))
	defer server.Close()

	sanitize := true
	pdf := NewPDFParser()
	pdf.ConfigureFromSetup(map[string]any{
		"parse_method":             "OpenDataLoader",
		"output_format":            "json",
		"opendataloader_apiserver": server.URL,
		"opendataloader_api_key":   "odl-secret",
		"hybrid":                   "docling-fast",
		"sanitize":                 sanitize,
	})

	res := pdf.ParseWithResult(t.Context(), "sample.pdf", []byte("%PDF-1.4\nmock"))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if got, want := res.OutputFormat, "json"; got != want {
		t.Fatalf("OutputFormat = %q, want %q", got, want)
	}
	if len(res.JSON) < 2 {
		t.Fatalf("JSON len = %d, want >=2", len(res.JSON))
	}
}

func TestPDFParser_ParseWithResult_OpenDataLoaderMarkdownFallback(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/convert/file" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"json_doc":null,"md_text":"# ODL Title\n\nODL Body\n"}`))
	}))
	defer server.Close()

	pdf := NewPDFParser()
	pdf.ConfigureFromSetup(map[string]any{
		"parse_method":             "OpenDataLoader",
		"output_format":            "markdown",
		"opendataloader_apiserver": server.URL,
	})
	res := pdf.ParseWithResult(t.Context(), "sample.pdf", []byte("%PDF-1.4\nmock"))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if !strings.Contains(res.Markdown, "ODL Title") {
		t.Fatalf("Markdown = %q, want ODL Title", res.Markdown)
	}
}

func TestPDFParser_ParseWithResult_OpenDataLoaderRequiresAPIServer(t *testing.T) {
	t.Setenv("OPENDATALOADER_APISERVER", "")
	pdf := NewPDFParser()
	pdf.ConfigureFromSetup(map[string]any{"parse_method": "OpenDataLoader"})
	res := pdf.ParseWithResult(t.Context(), "sample.pdf", []byte("%PDF-1.4\nmock"))
	if res.Err == nil || !strings.Contains(res.Err.Error(), "opendataloader_apiserver") {
		t.Fatalf("error = %v, want opendataloader_apiserver context", res.Err)
	}
}

func TestOpenDataLoaderItems_TableCellsFallback(t *testing.T) {
	root := map[string]any{
		"type": "table",
		"cells": []any{
			map[string]any{"row": 0, "content": "a"},
			map[string]any{"row": 0, "content": "b"},
		},
	}
	items := openDataLoaderItems(root)
	if len(items) != 1 {
		t.Fatalf("items len = %d, want 1", len(items))
	}
	if got, _ := json.Marshal(items[0]); !strings.Contains(string(got), "a | b") {
		t.Fatalf("item = %s, want row text", string(got))
	}
}

func TestOpenDataLoaderItems_TableCellsFallbackSparseRows(t *testing.T) {
	root := map[string]any{
		"type": "table",
		"cells": []any{
			map[string]any{"row": 0, "content": "a"},
			map[string]any{"row": 5, "content": "z"},
		},
	}
	items := openDataLoaderItems(root)
	if len(items) != 1 {
		t.Fatalf("items len = %d, want 1", len(items))
	}
	if got, _ := json.Marshal(items[0]); !strings.Contains(string(got), "z") {
		t.Fatalf("item = %s, want sparse row text", string(got))
	}
}

func TestOpenDataLoaderDoclingContract(t *testing.T) {
	const doc = `{"pages":{"1":{"size":{"height":560,"width":480}}},"texts":[{"label":"page_header","text":"ignored"},{"label":"section_header","text":"heading","prov":[{"page_no":1,"bbox":{"l":10,"r":160,"t":50,"b":100,"coord_origin":"TOPLEFT"}}]},{"label":"page_footer","text":"ignored"}],"tables":[{"data":{"num_rows":"2","num_cols":2,"table_cells":[{"text":"<row>","row_span":2},{"start_col_offset_idx":1,"text":42},{"start_row_offset_idx":1,"text":"covered"},{"start_row_offset_idx":1,"start_col_offset_idx":1,"text":"B & D"}]},"prov":[{"page_no":1,"bbox":{"l":10,"r":160,"t":400,"b":320,"coord_origin":"BOTTOMLEFT"}}]}],"pictures":[{"data":{"description":"a picture"}}]}`
	encoded, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	for name, body := range map[string]string{
		"flat": doc, "document": "{\"document\":" + doc + "}", "nested": "{\"document\":{\"json_content\":" + doc + "}}", "encoded": "{\"document\":{\"json_content\":" + string(encoded) + "}}",
	} {
		t.Run(name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/v1/convert/file" {
					http.NotFound(w, r)
					return
				}
				_, _ = io.WriteString(w, body)
			}))
			defer server.Close()
			pdf := NewPDFParser()
			pdf.ConfigureFromSetup(map[string]any{"parse_method": "OpenDataLoader", "output_format": "json", "opendataloader_apiserver": server.URL})
			result := pdf.ParseWithResult(t.Context(), "sample.pdf", []byte("%PDF"))
			if result.Err != nil || len(result.JSON) != 3 {
				t.Fatalf("unexpected result %+v", result)
			}
			first, table, picture := result.JSON[0], result.JSON[1], result.JSON[2]
			if first["text"] != "heading" || first["layout"] != "title" || !reflect.DeepEqual(first["_pdf_positions"], [][]any{{1, 10.0, 160.0, 50.0, 100.0}}) {
				t.Fatalf("heading = %v", first)
			}
			if table["doc_type_kwd"] != "table" || table["text"] != "<table><tr><td rowspan=\"2\">&lt;row&gt;</td><td>42</td></tr><tr><td>B &amp; D</td></tr></table>" || !reflect.DeepEqual(table["positions"], [][]any{{1, 10.0, 160.0, 160.0, 240.0}}) {
				t.Fatalf("table = %v", table)
			}
			if picture["doc_type_kwd"] != "image" || picture["text"] != "a picture" {
				t.Fatalf("picture = %v", picture)
			}
		})
	}
}

func TestOpenDataLoaderTableAndFallback(t *testing.T) {
	el := map[string]any{"num_rows": 1_000_000_000, "num_cols": "3", "table_cells": []any{
		map[string]any{"text": nil, "start_row_offset_idx": nil, "col_span": "2"},
		map[string]any{"text": "hidden", "start_col_offset_idx": 1},
		map[string]any{"text": "skip", "row_span": "bad"},
		map[string]any{"start_col_offset_idx": 2, "text": 42},
	}}
	if got := openDataLoaderTableHTML(el); got != "<table><tr><td colspan=\"2\"></td><td>42</td></tr></table>" {
		t.Fatalf("table: %q", got)
	}
	legacy := []any{map[string]any{"row": 0, "row_index": 12, "content": "first"}, map[string]any{"row": 1, "text": "second"}, map[string]any{"row": "not numeric", "text": "zero"}}
	if got := openDataLoaderCellsText(legacy); got != "first | zero\nsecond" {
		t.Fatalf("cells: %q", got)
	}
	for _, test := range []struct {
		body    string
		wantErr bool
	}{
		{"{\"document\":{\"json_content\":\"{\",\"md_content\":\"# fallback\"}}", false},
		{"{\"status\":\"failure\",\"md_text\":\"failed\"}", true},
		{"{}", true},
	} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { _, _ = io.WriteString(w, test.body) }))
		pdf := NewPDFParser()
		pdf.ConfigureFromSetup(map[string]any{"parse_method": "OpenDataLoader", "output_format": "markdown", "opendataloader_apiserver": server.URL})
		res := pdf.ParseWithResult(t.Context(), "sample.pdf", []byte("%PDF"))
		server.Close()
		if (res.Err != nil) != test.wantErr || !test.wantErr && !strings.Contains(res.Markdown, "# fallback") {
			t.Fatalf("response %s -> %+v", test.body, res)
		}
	}
}
