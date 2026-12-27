package parser

import (
	"archive/zip"
	"bytes"
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestXLSXParser_ParseWithResult_TCADPJSONIntegration(t *testing.T) {
	zipPayload := tcadpZipFixture(t)
	var server *httptest.Server
	server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/reconstruct_document":
			_, _ = w.Write([]byte(`{"DocumentRecognizeResultUrl":"` + server.URL + `/download.zip"}`))
		case "/download.zip":
			w.Header().Set("Content-Type", "application/zip")
			_, _ = w.Write(zipPayload)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	p := NewXLSXParser()
	p.ConfigureFromSetup(map[string]any{
		"parse_method":                 "TCADP parser",
		"output_format":                "json",
		"tcadp_apiserver":              server.URL,
		"tcadp_api_key":                "tcadp-secret",
		"table_result_type":            "1",
		"markdown_image_response_type": "1",
	})
	res := p.ParseWithResult(t.Context(), "sample.xlsx", []byte("mock xlsx content"))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if len(res.JSON) < 2 {
		t.Fatalf("JSON len = %d, want >=2", len(res.JSON))
	}
}

func TestXLSParser_ParseWithResult_TCADPJSONIntegration(t *testing.T) {
	zipPayload := tcadpZipFixture(t)
	var server *httptest.Server
	server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/reconstruct_document":
			_, _ = w.Write([]byte(`{"DocumentRecognizeResultUrl":"` + server.URL + `/download.zip"}`))
		case "/download.zip":
			_, _ = w.Write(zipPayload)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	p := NewXLSParser()
	p.ConfigureFromSetup(map[string]any{
		"parse_method":    "TCADP parser",
		"output_format":   "json",
		"tcadp_apiserver": server.URL,
		"tcadp_api_key":   "tcadp-secret",
	})
	res := p.ParseWithResult(t.Context(), "sample.xls", []byte("mock xls content"))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if len(res.JSON) < 2 {
		t.Fatalf("JSON len = %d, want >=2", len(res.JSON))
	}
}

func TestCSVParser_ParseWithResult_TCADPJSONIntegration(t *testing.T) {
	zipPayload := tcadpZipFixture(t)
	var server *httptest.Server
	server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/reconstruct_document":
			_, _ = w.Write([]byte(`{"DocumentRecognizeResultUrl":"` + server.URL + `/download.zip"}`))
		case "/download.zip":
			_, _ = w.Write(zipPayload)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	p := NewCSVParser()
	p.ConfigureFromSetup(map[string]any{
		"parse_method":    "TCADP parser",
		"output_format":   "json",
		"tcadp_apiserver": server.URL,
		"tcadp_api_key":   "tcadp-secret",
	})
	res := p.ParseWithResult(t.Context(), "sample.csv", []byte("a,b,c\n1,2,3"))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if len(res.JSON) < 2 {
		t.Fatalf("JSON len = %d, want >=2", len(res.JSON))
	}
}

func TestXLSXParser_ParseWithResult_TCADPMarkdownIntegration(t *testing.T) {
	zipPayload := tcadpZipFixture(t)
	var server *httptest.Server
	server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/reconstruct_document":
			_, _ = w.Write([]byte(`{"DocumentRecognizeResultUrl":"` + server.URL + `/download.zip"}`))
		case "/download.zip":
			_, _ = w.Write(zipPayload)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	p := NewXLSXParser()
	p.ConfigureFromSetup(map[string]any{
		"parse_method":    "TCADP parser",
		"output_format":   "markdown",
		"tcadp_apiserver": server.URL,
	})
	res := p.ParseWithResult(t.Context(), "sample.xlsx", []byte("mock xlsx content"))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if res.Markdown == "" {
		t.Fatal("Markdown is empty; want rendered content")
	}
}

func TestXLSXParser_ParseWithResult_TCADPRequiresAPIServer(t *testing.T) {
	p := NewXLSXParser()
	p.ConfigureFromSetup(map[string]any{"parse_method": "TCADP parser"})
	res := p.ParseWithResult(t.Context(), "sample.xlsx", []byte("mock xlsx content"))
	if res.Err == nil {
		t.Fatal("expected error about tcadp_apiserver, got nil")
	}
}

func TestXLSParser_ParseWithResult_TCADPRequiresAPIServer(t *testing.T) {
	p := NewXLSParser()
	p.ConfigureFromSetup(map[string]any{"parse_method": "TCADP parser"})
	res := p.ParseWithResult(t.Context(), "sample.xls", []byte("mock xls content"))
	if res.Err == nil {
		t.Fatal("expected error about tcadp_apiserver, got nil")
	}
}

func TestCSVParser_ParseWithResult_TCADPRequiresAPIServer(t *testing.T) {
	p := NewCSVParser()
	p.ConfigureFromSetup(map[string]any{"parse_method": "TCADP parser"})
	res := p.ParseWithResult(t.Context(), "sample.csv", []byte("mock csv content"))
	if res.Err == nil {
		t.Fatal("expected error about tcadp_apiserver, got nil")
	}
}

func TestXLSXParser_ParseWithResult_InvalidXLSXHandled(t *testing.T) {
	p := NewXLSXParser()
	res := p.ParseWithResult(t.Context(), "sample.xlsx", []byte("not a valid xlsx"))
	if res.Err == nil {
		t.Fatal("expected error for invalid xlsx, got nil")
	}
}

func TestXLSParser_ParseWithResult_InvalidXLSHandled(t *testing.T) {
	p := NewXLSParser()
	res := p.ParseWithResult(t.Context(), "sample.xls", []byte("not a valid xls"))
	if res.Err == nil {
		t.Fatal("expected error for invalid xls, got nil")
	}
}

func TestCSVParser_ParseWithResult_DefaultCSVBehavior(t *testing.T) {
	p := NewCSVParser()
	res := p.ParseWithResult(t.Context(), "sample.csv", []byte("a,b\n1,2"))
	if res.Err != nil {
		t.Fatalf("ParseWithResult: %v", res.Err)
	}
	if got, want := res.OutputFormat, "html"; got != want {
		t.Fatalf("OutputFormat = %q, want %q", got, want)
	}
	if res.HTML == "" {
		t.Fatal("HTML is empty; want rendered table")
	}
}

func TestXLSXParser_ConfigureFromSetup_TCADP(t *testing.T) {
	p := NewXLSXParser()
	p.ConfigureFromSetup(map[string]any{
		"parse_method":                 "TCADP parser",
		"output_format":                "json",
		"tcadp_apiserver":              "https://tcadp.example.com",
		"tcadp_api_key":                "secret",
		"table_result_type":            "2",
		"markdown_image_response_type": "2",
	})
	if got, want := p.ParseMethod, "TCADP parser"; got != want {
		t.Fatalf("ParseMethod = %q, want %q", got, want)
	}
	if got, want := p.OutputFormat, "json"; got != want {
		t.Fatalf("OutputFormat = %q, want %q", got, want)
	}
	if got, want := p.TCADPAPIServer, "https://tcadp.example.com"; got != want {
		t.Fatalf("TCADPAPIServer = %q, want %q", got, want)
	}
	if got, want := p.TCADPTableResultType, "2"; got != want {
		t.Fatalf("TCADPTableResultType = %q, want %q", got, want)
	}
	if got, want := p.TCADPMarkdownImageResponseType, "2"; got != want {
		t.Fatalf("TCADPMarkdownImageResponseType = %q, want %q", got, want)
	}
}

func TestXLSXTemplateDeepDOC(t *testing.T) {
	var buf bytes.Buffer
	w := zip.NewWriter(&buf)
	for path, body := range map[string]string{
		"xl/workbook.xml":            `<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Questions" r:id="s"/></sheets></workbook>`,
		"xl/_rels/workbook.xml.rels": `<Relationships><Relationship Id="s" Target="worksheets/s.xml" Type="urn/worksheet"/></Relationships>`,
		"xl/worksheets/s.xml":        `<worksheet><sheetData><row><c r="A1" t="inlineStr"><is><t>Q</t></is></c><c r="B1" t="inlineStr"><is><t>A</t></is></c></row><row><c r="A2" t="inlineStr"><is><t>x &amp; y</t></is></c><c r="B2"><v>5</v></c></row></sheetData></worksheet>`,
	} {
		f, err := w.Create(path)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = f.Write([]byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	p := NewXLSXParser()
	p.ConfigureFromSetup(map[string]any{"parse_method": "DeepDOC", "output_format": "html"})
	got := p.ParseWithResult(t.Context(), "qa.xlsx", buf.Bytes())
	if got.Err != nil || got.OutputFormat != "html" || !strings.Contains(got.HTML, "<th>Q</th><th>A</th>") || !strings.Contains(got.HTML, "<td>x &amp; y</td><td>5</td>") {
		t.Fatalf("unexpected spreadsheet: %+v", got)
	}
}

func TestSpreadsheetParserHonorsTaskCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	for _, p := range []interface {
		ConfigureFromSetup(map[string]any)
		ParseWithResult(context.Context, string, []byte) ParseResult
	}{NewXLSParser(), NewXLSXParser(), NewCSVParser()} {
		p.ConfigureFromSetup(map[string]any{"parse_method": "tcadp", "tcadp_apiserver": "http://127.0.0.1:1"})
		res := p.ParseWithResult(ctx, "test", []byte("sample"))
		if !errors.Is(res.Err, context.Canceled) {
			t.Errorf("%T: %v", p, res.Err)
		}
	}
}
