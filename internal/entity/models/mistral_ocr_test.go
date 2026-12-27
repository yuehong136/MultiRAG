package models

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func testMistralOCR(t *testing.T, handler http.HandlerFunc) *MistralOCRModel {
	t.Helper()
	srv := providerTestServer(t, handler)
	t.Cleanup(srv.Close)
	driver, err := NewModelFactory().CreateModelDriver("Mistral OCR", map[string]string{"default": srv.URL + "/private/"}, URLSuffix{Models: "models", OCR: "ocr"})
	if err != nil || driver.Name() != "mistral_ocr" {
		t.Fatalf("factory did not select Mistral OCR: %v", err)
	}
	return driver.(*MistralOCRModel)
}

func TestMistralOCRPDF(t *testing.T) {
	var calls atomic.Int32
	data := []byte("%PDF-1.7\nsample")
	key := `{"api_key":{"MISTRAL_OCR_API_KEY":"fixture","MISTRAL_OCR_KEEP_HEADER_FOOTER":"1","mistral_ocr_table_format":"markdown"}}`
	api := &APIConfig{APIKey: &key}
	name := "mistral-ocr-latest"
	m := testMistralOCR(t, func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		if r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("wrong token")
		}
		if n == 1 {
			if r.Method != http.MethodGet || r.RequestURI != "/private/models" || r.ContentLength != 0 {
				t.Error("expected bodyless check")
			}
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		if r.Method != http.MethodPost || r.RequestURI != "/private/ocr" || r.Header.Get("Content-Type") != "application/json" {
			t.Error("wrong OCR endpoint")
		}
		var body struct {
			Model         string
			Document      map[string]string
			Pages         []int
			Format        string `json:"table_format"`
			IncludeBlocks bool   `json:"include_blocks"`
			Images        *bool  `json:"include_image_base64"`
		}
		if json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != name || body.Format != "markdown" || !body.IncludeBlocks || body.Images == nil || *body.Images ||
			body.Document["type"] != "document_url" || body.Document["document_url"] != "data:application/pdf;base64,"+base64.StdEncoding.EncodeToString(data) ||
			(n == 2 && !slices.Equal(body.Pages, []int{0, 3})) || (n == 3 && body.Pages != nil) {
			t.Error("PDF request lost page selection, content or settings")
		}
		fmt.Fprint(w, `{"pages":[{"index":3,"markdown":"last"},{"index":0,"dimensions":{"width":200,"height":400},"blocks":[{"type":"header","content":"heading","top_left_x":0},{"type":"text","content":"first"}]}]}`)
	})
	if keep, err := m.KeepHeaderFooter(api); err != nil || !keep {
		t.Fatal("lost structured header setting")
	}
	if err := m.CheckConnection(t.Context(), api); err != nil || calls.Load() != 1 {
		t.Fatal(err)
	}
	in := []int{3, 0, 3}
	pages, err := m.ParsePDF(t.Context(), &name, data, api, in)
	if err != nil || !slices.Equal(in, []int{3, 0, 3}) || len(pages) != 2 || pages[0].Index != 0 || pages[0].Dimensions.Width != 200 || pages[1].Index != 3 || pages[1].Markdown != "last" {
		t.Fatal("invalid normalized pages", err)
	}
	if block := pages[0].Blocks[0]; block.TopLeftX == nil || *block.TopLeftX != 0 || block.TopLeftY != nil {
		t.Fatal("lost origin or invented missing coordinate")
	}
	text, err := m.OCRFile(t.Context(), &name, data, api, nil, nil)
	if err != nil || *text.Text != "heading\n\nfirst\n\nlast" {
		t.Fatal("unexpected plain OCR result", err)
	}
	if pages, err = m.ParsePDF(t.Context(), &name, data, api, []int{}); err != nil || len(pages) != 0 {
		t.Fatal("empty range", err)
	}
	if _, err = m.ParsePDF(t.Context(), &name, data, api, []int{-1}); err == nil {
		t.Fatal("negative page accepted")
	}
	for _, value := range []string{"", `{"api_key":"x","api_key":"y"}`, `{"MISTRAL_OCR_BASE_URL":"https://elsewhere.invalid","api_key":"key"}`, `{"api_key":"key","mistral_ocr_table_format":"invalid"}`} {
		if m.CheckConnection(t.Context(), &APIConfig{APIKey: &value}) == nil {
			t.Error("invalid configuration accepted")
		}
	}
	if calls.Load() != 3 {
		t.Fatal("unexpected external request")
	}
}

func TestMistralOCRLargePDFCleanup(t *testing.T) {
	key, name := "fixture", "mistral-ocr-latest"
	data := make([]byte, (20<<20)+1)
	copy(data, "%PDF-1.7")
	for _, mode := range []string{"success", "signed-failure", "cancel", "cleanup-failure"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			var seq atomic.Int32
			end := int32(4)
			if mode == "signed-failure" {
				end = 3
			}
			m := testMistralOCR(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer fixture" {
					t.Error("wrong bearer")
				}
				switch n := seq.Add(1); n {
				case 1:
					if r.RequestURI != "/private/files" || r.Method != "POST" || r.ParseMultipartForm(32<<20) != nil || r.FormValue("purpose") != "ocr" {
						t.Error("invalid upload")
						return
					}
					file, h, err := r.FormFile("file")
					if err != nil {
						t.Error(err)
						return
					}
					defer file.Close()
					if h.Filename != "document.pdf" || h.Header.Get("Content-Type") != "application/pdf" || h.Size != int64(len(data)) {
						t.Error("invalid upload body")
					}
					fmt.Fprint(w, `{"id":"file-id"}`)
				case 2:
					if r.RequestURI != "/private/files/file-id/url?expiry=24" || r.Method != "GET" {
						t.Error("wrong signed URL request")
					}
					if mode == "signed-failure" {
						http.Error(w, "private-supplier", 401)
						return
					}
					fmt.Fprint(w, `{"url":"https://private.invalid/file?token=private-token"}`)
				case end:
					if r.RequestURI != "/private/files/file-id" || r.Method != "DELETE" {
						t.Error("upload not deleted")
					}
					if mode == "cleanup-failure" {
						http.Error(w, "private-supplier", 500)
						return
					}
					w.WriteHeader(204)
				default:
					body, err := io.ReadAll(r.Body)
					if err != nil || r.RequestURI != "/private/ocr" || r.Method != "POST" || !bytes.Contains(body, []byte("private-token")) {
						t.Error("invalid signed PDF request")
					}
					if mode == "cancel" {
						cancel()
						return
					}
					fmt.Fprint(w, `{"pages":[{"index":0,"markdown":"result"}]}`)
				}
			})
			pages, err := m.ParsePDF(ctx, &name, data, &APIConfig{APIKey: &key}, nil)
			if seq.Load() != end || (mode == "success") != (err == nil && len(pages) == 1) || (mode != "success" && (pages != nil || err == nil || strings.Contains(err.Error(), "private") || strings.Contains(err.Error(), "fixture"))) || mode == "cancel" && !errors.Is(err, context.Canceled) {
				t.Fatalf("cleanup sequence %d: %v", seq.Load(), err)
			}
		})
	}
}

func TestMistralOCRFailureIsolation(t *testing.T) {
	key, name := `{"api_key":"fixture"}`, "mistral-ocr-latest"
	for _, code := range []int{401, 403, 429, 500, 307, 200} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			m := testMistralOCR(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/private/models" {
					t.Error("followed redirect")
					return
				}
				if code == 307 {
					w.Header().Set("Location", "/redirect")
				}
				if code == 200 {
					<-r.Context().Done()
					return
				}
				http.Error(w, "fixture raw response", code)
			})
			ctx, cancel := context.WithTimeout(t.Context(), 250*time.Millisecond)
			defer cancel()
			err := m.CheckConnection(ctx, &APIConfig{APIKey: &key})
			if err == nil || strings.Contains(err.Error(), "fixture") || strings.Contains(err.Error(), "private") || code == 200 && !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("credential or endpoint leaked: %v", err)
			}
		})
	}
	for _, body := range []string{"null", "[]", "fixture invalid"} {
		m := testMistralOCR(t, func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, body) })
		if err := m.CheckConnection(t.Context(), &APIConfig{APIKey: &key}); err == nil || strings.Contains(err.Error(), "fixture") {
			t.Fatal("accepted invalid model response", err)
		}
	}
	for _, body := range []string{`{"pages":[]}`, `{"pages":[{"index":1}]}`, `{"pages":[{"index":0},{"index":0}]}`, `{"pages":[{}]}`, `{"error":"fixture"}`} {
		m := testMistralOCR(t, func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, body) })
		if result, err := m.ParsePDF(t.Context(), &name, []byte("%PDF-1.7"), &APIConfig{APIKey: &key}, []int{0}); err == nil || result != nil || strings.Contains(err.Error(), "fixture") {
			t.Errorf("invalid result: %v", err)
		}
	}
}

func TestMistralOCRModelProbeStatusAndDeadline(t *testing.T) {
	key := "probe-secret"
	for _, code := range []int{200, 201, 202, 204, 206} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			m := testMistralOCR(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet || r.URL.Path != "/private/models" || r.Header.Get("Authorization") != "Bearer "+key {
					t.Error("unexpected request")
				}
				w.WriteHeader(code)
				if code != 204 {
					fmt.Fprint(w, `{"data":[],"private":"probe-secret"}`)
				}
			})
			transport := m.httpClient.Transport
			attempts := 0
			m.httpClient.Transport = providerContractTransport(func(r *http.Request) (*http.Response, error) {
				attempts++
				deadline, ok := r.Context().Deadline()
				if !ok || time.Until(deadline) > 10*time.Second {
					t.Error("probe has no ten-second upper bound")
				}
				return transport.RoundTrip(r)
			})
			err := m.CheckConnection(t.Context(), &APIConfig{APIKey: &key})
			if attempts != 1 || (err == nil) != (code == 200) || err != nil && (strings.Contains(err.Error(), key) || !strings.Contains(err.Error(), fmt.Sprint(code))) {
				t.Fatalf("attempts %d, error %v", attempts, err)
			}
		})
	}
}
