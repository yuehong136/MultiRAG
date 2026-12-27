package parser

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"multirag/internal/utility"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func tcadpPresentationArchive(t *testing.T) []byte {
	t.Helper()
	var buf bytes.Buffer
	w := zip.NewWriter(&buf)
	f, err := w.Create("items.json")
	if err != nil {
		t.Fatal(err)
	}
	_, err = f.Write([]byte(`[{"type":"text","content":"intro","page":1},{"type":"image","caption":"figure","page_number":7},{"type":"table","table_data":{"rows":[["A","B"]]},"page_idx":7},{"type":"equation","content":"x","page_no":7},{"type":"text","content":"unknown"}]`))
	if err != nil {
		t.Fatal(err)
	}
	if err = w.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestTCADPSlidesUseActualContainerAndSelectedFields(t *testing.T) {
	body := tcadpPresentationArchive(t)
	for _, typ := range []utility.FileType{utility.FileTypePPT, utility.FileTypePPTX} {
		t.Run(string(typ), func(t *testing.T) {
			requests := make(chan string, 3)
			s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests <- r.Method
				if r.Header.Get("Authorization") != "Bearer test-key" {
					t.Error("bad authorization")
				}
				if r.Method == "POST" && r.URL.Path == "/reconstruct_document" {
					var payload map[string]any
					if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
						t.Error(err)
					}
					cfg, _ := payload["config"].(map[string]any)
					if payload["file_type"] != strings.ToUpper(string(typ)) || payload["file_base64"] != "ZGVjaw==" || payload["file_start_page_number"] != float64(1) || payload["file_end_page_number"] != float64(1000) || cfg["TableResultType"] != "2" || cfg["MarkdownImageResponseType"] != "0" {
						t.Errorf("unexpected body %v", payload)
					}
					fmt.Fprintf(w, "{\"DocumentRecognizeResultUrl\":\"http://%s/out\"}", r.Host)
				} else if r.Method == "GET" && r.URL.Path == "/out" {
					_, _ = w.Write(body)
				} else {
					w.WriteHeader(404)
				}
			}))
			defer s.Close()
			parser, err := GetParser(typ)
			if err != nil {
				t.Fatal(err)
			}
			cfg, ok := parser.(interface{ ConfigureFromSetup(map[string]any) })
			if !ok {
				t.Fatal("missing slides config")
			}
			cfg.ConfigureFromSetup(map[string]any{"output_format": "json", "parse_method": "TCADP parser", "tcadp_apiserver": s.URL, "tcadp_api_key": "test-key", "table_result_type": "2", "markdown_image_response_type": "0"})
			got := parser.ParseWithResult(t.Context(), "deck."+string(typ), []byte("deck"))
			if got.Err != nil || got.OutputFormat != "json" || len(got.JSON) != 5 || len(requests) != 2 {
				t.Fatalf("slides: %v; rows=%d requests=%d", got.Err, len(got.JSON), len(requests))
			}
			for i, want := range []string{"intro", "figure", "A | B", "$$x$$", "unknown"} {
				if got.JSON[i]["text"] != want {
					t.Errorf("row %d: %v", i, got.JSON[i])
				}
				if i == 4 {
					if got.JSON[i]["positions"] != nil || got.JSON[i]["page_number"] != nil {
						t.Errorf("fabricated page: %v", got.JSON[i])
					}
					continue
				}
				page := 7
				if i == 0 {
					page = 1
				}
				b, _ := json.Marshal(got.JSON[i]["positions"])
				if got.JSON[i]["page_number"] != page || string(b) != fmt.Sprintf("[[%d,0,0,0,0]]", page) {
					t.Errorf("row %d: %v", i, got.JSON[i])
				}
			}
			ctx, cancel := context.WithCancel(t.Context())
			cancel()
			if got := parser.ParseWithResult(ctx, "deck."+string(typ), []byte("x")); !errors.Is(got.Err, context.Canceled) || len(requests) != 2 {
				t.Fatalf("cancel: %v", got.Err)
			}
			cfg.ConfigureFromSetup(map[string]any{"parse_method": "deepdoc", "output_format": "json"})
			if got := parser.ParseWithResult(t.Context(), "deck."+string(typ), []byte("not slides")); got.Err == nil || len(requests) != 2 {
				t.Fatalf("local fallback: %v", got.Err)
			}
		})
	}
}

func TestTCADPPageFieldsAreOneBasedAndIntegral(t *testing.T) {
	for _, key := range []string{"page", "page_number", "page_no", "page_idx", "page_index", "page_num"} {
		for _, raw := range []any{7.0, 0, -1, 2.7, true, "garbage"} {
			got := tcadpAnyToItems(map[string]any{"content": "body", key: raw})[0]
			if raw == 7.0 {
				if got["page_number"] != 7 {
					t.Errorf("%s: %v", key, got)
				}
			} else if got["positions"] != nil {
				t.Errorf("bad page %v", got)
			}
		}
	}
}

func TestTCADPDownloadErrorsCannotLeakResults(t *testing.T) {
	for _, code := range []int{200, 401, 403, 500} {
		s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == "POST" {
				fmt.Fprintf(w, "{\"DocumentRecognizeResultUrl\":\"http://%s/secret?token=private\"}", r.Host)
				return
			}
			w.WriteHeader(code)
			_, _ = w.Write([]byte("private content"))
		}))
		for _, typ := range []utility.FileType{utility.FileTypePPT, utility.FileTypePPTX, utility.FileTypePDF, utility.FileTypeXLSX} {
			p, err := GetParser(typ)
			if err != nil {
				t.Fatal(err)
			}
			cfg, ok := p.(interface{ ConfigureFromSetup(map[string]any) })
			if !ok {
				t.Errorf("missing %s", typ)
				continue
			}
			cfg.ConfigureFromSetup(map[string]any{"parse_method": "tcadp", "tcadp_apiserver": s.URL, "output_format": "json"})
			got := p.ParseWithResult(t.Context(), "deck."+string(typ), []byte("x"))
			want := "zip"
			if code != 200 {
				want = fmt.Sprintf("download HTTP %d", code)
			}
			if got.Err == nil || strings.Contains(got.Err.Error(), "private") || !strings.Contains(got.Err.Error(), want) || len(got.JSON) != 0 {
				t.Errorf("%s HTTP %d: %v", typ, code, got.Err)
			}
		}
		s.Close()
	}
}

func TestTCADPRejectsUntrustedResultServerAndOversizedZip(t *testing.T) {
	var leaked atomic.Int32
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { leaked.Add(1) }))
	defer other.Close()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, "{\"DocumentRecognizeResultUrl\":\"%s/out?token=private\"}", other.URL)
	}))
	defer server.Close()
	p := NewPPTXParser()
	p.ConfigureFromSetup(map[string]any{"parse_method": "tcadp_parser", "tcadp_apiserver": server.URL, "tcadp_api_key": "private"})
	got := p.ParseWithResult(t.Context(), "deck.pptx", []byte("x"))
	if got.Err == nil || !strings.Contains(got.Err.Error(), "unsafe") || strings.Contains(got.Err.Error(), "private") || leaked.Load() != 0 {
		t.Fatalf("foreign host request: %v", got.Err)
	}
	raw := tcadpPresentationArchive(t)
	index := bytes.Index(raw, []byte("PK\x01\x02"))
	if index < 0 {
		t.Fatal("missing central directory")
	}
	binary.LittleEndian.PutUint32(raw[index+24:index+28], maxPDFResponseBytes+1)
	if rows, _, err := tcadpItemsFromZip(raw); err == nil || len(rows) > 0 || !strings.Contains(err.Error(), "too large") {
		t.Fatalf("invalid ZIP budget: %v", err)
	}
	t.Setenv("TCADP_APISERVER", "")
	p.ConfigureFromSetup(map[string]any{"parse_method": "tcadp"})
	if got := p.ParseWithResult(t.Context(), "deck.pptx", []byte("x")); got.Err == nil || !strings.Contains(got.Err.Error(), "requires") {
		t.Fatalf("absent endpoint: %v", got.Err)
	}
}
