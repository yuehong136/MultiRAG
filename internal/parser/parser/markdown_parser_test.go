package parser

import (
	"encoding/base64"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func TestMarkdownParser_ParseWithResult_Basic(t *testing.T) {
	p, err := NewMarkdownParser(GoMarkdown)
	if err != nil {
		t.Fatalf("NewMarkdownParser: %v", err)
	}
	md := "# Hello\n\nThis is a paragraph.\n\n* List item 1\n* List item 2\n\n```go\nfunc main() {}\n```\n"
	res := p.ParseWithResult(t.Context(), "test.md", []byte(md))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if got, want := res.OutputFormat, "json"; got != want {
		t.Fatalf("OutputFormat = %q, want %q", got, want)
	}
	if len(res.JSON) == 0 {
		t.Fatal("JSON is empty; want at least one item")
	}
	// Verify heading
	if got, _ := res.JSON[0]["text"].(string); got != "Hello" {
		t.Fatalf("first item text = %q, want %q", got, "Hello")
	}
	if got, _ := res.JSON[0]["ck_type"].(string); got != "heading" {
		t.Fatalf("first item ck_type = %q, want %q", got, "heading")
	}
}

func TestMarkdownParser_ParseWithResult_EmptyInput(t *testing.T) {
	p, _ := NewMarkdownParser(GoMarkdown)
	res := p.ParseWithResult(t.Context(), "empty.md", []byte(""))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if len(res.JSON) != 1 {
		t.Fatalf("len(JSON) = %d, want 1", len(res.JSON))
	}
}

func TestMarkdownParser_ParseWithResult_ImageDataURI(t *testing.T) {
	p, _ := NewMarkdownParser(GoMarkdown)
	// 1×1 pixel transparent PNG encoded as data URI
	pixelPNG := make([]byte, 68) // minimal 1x1 PNG header
	pixelB64 := base64.StdEncoding.EncodeToString([]byte("fake-png-data"))
	md := "Some text with an image\n![test](data:image/png;base64," + pixelB64 + ")\n"
	_ = pixelPNG
	res := p.ParseWithResult(t.Context(), "test.md", []byte(md))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	// Find the image item
	found := false
	for _, item := range res.JSON {
		if kd, _ := item["doc_type_kwd"].(string); kd == "image" {
			found = true
			if img, ok := item["image"].(string); !ok || img != pixelB64 {
				t.Fatalf("image data = %q, want %q", img, pixelB64)
			}
			break
		}
	}
	if !found {
		t.Fatal("no item with doc_type_kwd == 'image' found")
	}
}

func TestMarkdownParser_ParseWithResult_NoImage(t *testing.T) {
	p, _ := NewMarkdownParser(GoMarkdown)
	md := "# Title\n\nJust some text, no images here.\n\nMore text."
	res := p.ParseWithResult(t.Context(), "test.md", []byte(md))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	for _, item := range res.JSON {
		if kd, _ := item["doc_type_kwd"].(string); kd == "image" {
			t.Fatal("unexpected image item in text-only markdown")
		}
	}
}

func TestMarkdownParser_ConfigureFromSetup(t *testing.T) {
	p, _ := NewMarkdownParser(GoMarkdown)
	p.ConfigureFromSetup(map[string]any{
		"parse_method":          "deepdoc",
		"output_format":         "json",
		"vlm":                   map[string]any{"llm_id": "gpt-4-vision"},
		"flatten_media_to_text": false,
	})
	if p.ParseMethod != "deepdoc" {
		t.Fatalf("ParseMethod = %q, want %q", p.ParseMethod, "deepdoc")
	}
	if p.OutputFormat != "json" {
		t.Fatalf("OutputFormat = %q, want %q", p.OutputFormat, "json")
	}
	if p.VLM == nil {
		t.Fatal("VLM is nil; want map")
	}
	if id, _ := p.VLM["llm_id"].(string); id != "gpt-4-vision" {
		t.Fatalf("VLM[llm_id] = %q, want %q", id, "gpt-4-vision")
	}
}

func TestMarkdownParser_ConfigureFromSetup_NilSafe(t *testing.T) {
	p, _ := NewMarkdownParser(GoMarkdown)
	p.ConfigureFromSetup(nil) // should not panic
	if p.ParseMethod != "" {
		t.Fatalf("ParseMethod should be empty after nil setup, got %q", p.ParseMethod)
	}
}

func TestResolveMarkdownImage_DataURI(t *testing.T) {
	b64 := base64.StdEncoding.EncodeToString([]byte("fakeimage"))
	md := "![alt](data:image/png;base64," + b64 + ")"
	result, found := resolveMarkdownImage(markdownNew().Parse([]byte(md)))
	if !found {
		t.Fatal("expected image found for data URI")
	}
	if result != b64 {
		t.Fatalf("got %q, want %q", result, b64)
	}
}

func TestResolveMarkdownImage_NoImage(t *testing.T) {
	_, found := resolveMarkdownImage(markdownNew().Parse([]byte("# Hello\nNo image here")))
	if found {
		t.Fatal("expected no image found")
	}
}

func TestResolveMarkdownImage_HTTPImage(t *testing.T) {
	// httptest servers bind loopback, which the SSRF guard rejects by
	// default. Allow loopback for this test so the HTTP fetch path is
	// exercised (production keeps ssrfAllowLoopback == false).
	prev := ssrfAllowLoopback
	ssrfAllowLoopback = true
	defer func() { ssrfAllowLoopback = prev }()

	// Start a test HTTP server serving a fake PNG
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "image/png")
		w.Write([]byte("fake-png-bytes"))
	}))
	defer ts.Close()

	md := "![alt](" + ts.URL + "/image.png)"
	result, found := resolveMarkdownImage(markdownNew().Parse([]byte(md)))
	if !found {
		t.Fatal("expected image found for HTTP URL")
	}
	expectedB64 := base64.StdEncoding.EncodeToString([]byte("fake-png-bytes"))
	if result != expectedB64 {
		t.Fatalf("got %q, want %q", result, expectedB64)
	}
}

func TestFetchImageAsBase64_RejectsCredentials(t *testing.T) {
	_, err := fetchImageAsBase64("https://user:pass@example.com/img.png")
	if err == nil {
		t.Fatal("expected error for URL with credentials")
	}
}

func TestFetchImageAsBase64_InvalidURL(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNotFound)
	}))
	defer ts.Close()

	_, err := fetchImageAsBase64(ts.URL + "/nonexistent.png")
	if err == nil {
		t.Fatal("expected error for 404 response")
	}
}

func TestMarkdownFencedExamplesRemainCode(t *testing.T) {
	parser, err := NewMarkdownParser(GoMarkdown)
	if err != nil {
		t.Fatal(err)
	}
	pipe := "| Name | Value |\n| --- | --- |\n| A | 1 |"
	html := "<table class=\"sample\">\n<tr><td>Only example</td></tr>\n</table>"
	example := pipe + "\n" + html + "\n![demo](data:image/png;base64,ZmFrZQ==)"
	for _, marker := range []string{"\x60\x60\x60", "~~~~"} {
		for _, close := range []string{marker, marker + marker[:1], ""} {
			fence := marker + "markdown\n" + example
			want := 2
			if close != "" {
				fence += "\n" + close + "\n\n" + html
				want++
			}
			input := strings.ReplaceAll(pipe+"\n\n"+fence+"\n", "\n", "\r\n")
			result := parser.ParseWithResult(t.Context(), "guide.md", []byte(input))
			items := result.JSON
			if result.Err != nil || len(items) != want || items[0]["doc_type_kwd"] != "table" ||
				items[1]["ck_type"] != "code" || items[1]["doc_type_kwd"] != "text" ||
				!strings.Contains(items[1]["text"].(string), example) {
				t.Fatalf("marker=%q close=%q items=%#v err=%v", marker, close, items, result.Err)
			}
			if close != "" && (items[2]["doc_type_kwd"] != "table" || !strings.Contains(items[2]["text"].(string), "Only example")) {
				t.Fatalf("HTML outside fence = %#v", items[2])
			}
			for _, item := range items {
				if item["image"] != nil {
					t.Fatal("fenced example was resolved as an image")
				}
			}
		}
	}
}

func TestMarkdownFencedExampleDoesNotFetchImage(t *testing.T) {
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { calls++ }))
	defer server.Close()
	ssrfAllowLoopback = true
	defer func() { ssrfAllowLoopback = false }()
	p, _ := NewMarkdownParser(GoMarkdown)
	src := "Before\n\n~~~~\n![demo](" + server.URL + "/sample.png)\n~~~\n| A | B |\n| --- | --- |\n| 1 | 2 |\n~~~~\n\nAfter"
	result := p.ParseWithResult(t.Context(), "doc.md", []byte(src))
	if result.Err != nil || len(result.JSON) != 3 || result.JSON[1]["ck_type"] != "code" || calls != 0 {
		t.Fatalf("got %#v calls=%d", result, calls)
	}
}

func TestMarkdownFlattenKeepsPayloadAndDoesNotRefetch(t *testing.T) {
	prev := ssrfAllowLoopback
	ssrfAllowLoopback = true
	defer func() { ssrfAllowLoopback = prev }()
	var calls atomic.Int32
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "image/png")
		_, _ = w.Write([]byte("image bytes"))
	}))
	defer ts.Close()
	sample := []byte("![photo](" + ts.URL + "/file)\n\n| A | B |\n| --- | --- |\n| table | here |\n\n```md\n![example](" + ts.URL + "/skip)\n```")
	p, _ := NewMarkdownParser(GoMarkdown)
	for _, flag := range []bool{true, false} {
		p.ConfigureFromSetup(map[string]any{"flatten_media_to_text": flag})
		r := p.ParseWithResult(t.Context(), "doc.md", sample)
		if r.Err != nil || len(r.JSON) != 3 || r.JSON[0]["image"] != base64.StdEncoding.EncodeToString([]byte("image bytes")) || !strings.Contains(itemText(r.JSON[1]), "<td>here</td>") || r.JSON[2]["ck_type"] != "code" {
			t.Fatalf("%t: %#v", flag, r)
		}
		for i, kind := range []string{"image", "table", "text"} {
			if flag {
				kind = "text"
			}
			if r.JSON[i]["doc_type_kwd"] != kind {
				t.Errorf("flag %t: %#v", flag, r.JSON[i])
			}
		}
	}
	if calls.Load() != 2 {
		t.Errorf("image fetched %d times", calls.Load())
	}
}

func TestMarkdownServiceTableRetainsSurroundingBlocks(t *testing.T) {
	for _, eol := range []string{"\n", "\r\n"} {
		p, err := NewMarkdownParser(GoMarkdown)
		if err != nil {
			t.Fatal(err)
		}
		sample := strings.Join([]string{"[M03] Package comparison", "", "| Check item | Basic 699 CNY | Advanced 1299 CNY |", "| --- | :---: | ---: |", "| Blood routine / Urine routine | Yes | Yes |", "", "All packages require fasting."}, eol)
		result := p.ParseWithResult(t.Context(), "ordered.md", []byte(sample))
		if result.Err != nil || len(result.JSON) != 3 {
			t.Fatalf("unexpected result: %#v", result)
		}
		if !strings.Contains(itemText(result.JSON[0]), "Package comparison") || !strings.Contains(itemText(result.JSON[2]), "All packages require fasting.") {
			t.Fatalf("lost text or changed order: %#v", result.JSON)
		}
		body := itemText(result.JSON[1])
		if result.JSON[1]["doc_type_kwd"] != "table" || strings.Count(body, "<table") != 1 || !strings.Contains(body, "<th>Check item</th>") || !strings.Contains(body, "<td>Blood routine / Urine routine</td>") || strings.Contains(body, "| Check item |") {
			t.Errorf("table representation: %q", body)
		}
	}
}
