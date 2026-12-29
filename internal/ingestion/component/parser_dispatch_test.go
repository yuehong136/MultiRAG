//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

// Dispatch tests pin the routing contract:
//
//   - FileTypeOTHER + missing setups → text-page mode.
//   - FileTypeMarkdown → JSON payload family on the matching output
//     key, with the pages slice preserved.
//   - FileTypePDF + setups["pdf"].output_format set to a value not
//     in allowed_output_format["pdf"] → component errors with the
//     format-mismatch message (matches the Python check() behavior).

package component

import (
	"archive/zip"
	"bytes"
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"gorm.io/gorm"
	modelModule "multirag/internal/entity/models"

	"multirag/internal/entity"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/utility"
)

type captureSetupConfigurer struct {
	setup map[string]any
}

func (c *captureSetupConfigurer) ConfigureFromSetup(setup map[string]any) {
	c.setup = setup
}

// TestDispatch_OutputFormatValidation_Allowed is the happy-path
// pin: a Markdown file with output_format=json passes the
// allowed_output_format check and runs the structured dispatch.
func TestDispatch_OutputFormatValidation_Allowed(t *testing.T) {
	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	// Defaults already include markdown → {text, json}.
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("# Title\n\nbody\n"),
		"doc_id":    "doc.md",
		"file_type": "md",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["output_format"], "json"; got != want {
		t.Errorf("output_format = %v, want %v", got, want)
	}
	jsonItems, ok := out["json"].([]map[string]any)
	if !ok {
		t.Fatalf("json payload missing or wrong type: %T", out["json"])
	}
	if len(jsonItems) == 0 {
		t.Errorf("json payload empty; want at least 1 item")
	}
	// Pages must still exist for chunker-side consumers.
	pages, ok := out["pages"].([]schema.Page)
	if !ok || len(pages) == 0 {
		t.Errorf("pages slice missing or empty: %T", out["pages"])
	}
	if ok && len(pages) > 0 {
		if got, _ := pages[0]["text"].(string); !strings.Contains(got, "Title") {
			t.Errorf("pages[0].text = %q, want content containing Title", got)
		}
	}
	// File metadata is carried through dispatch.
	if fm, ok := out["file"].(map[string]any); !ok || fm["name"] != "doc.md" {
		t.Errorf("file metadata missing or wrong: %+v", out["file"])
	}
}

// TestDispatch_OutputFormatValidation_Rejection pins the
// whitelist enforcement: a request for output_format=html on the
// markdown family is rejected because markdown's allowed list is
// {text, json}. The component must surface this as a hard error
// before any fallback so a misconfigured template cannot silently
// degrade.
func TestDispatch_OutputFormatValidation_Rejection(t *testing.T) {
	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	// Override the markdown setup to ask for an unsupported format.
	// The key is "markdown" (the python-side family identifier),
	// NOT "md" — utility.FileTypeMarkdown happens to be the string
	// "md" but the setup key is the family name. resolveOutputFormat
	// looks up setups[string(fileType)], so the fileType passed in
	// here must match the setup key.
	setups["markdown"] = schema.ParserSetup{"output_format": "html"}
	// inputs["file_type"] must also be "markdown" so fileTypeFromInputs
	// returns a FileType whose string form matches the setup key.
	c := &ParserComponent{Param: param, Setups: setups}

	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("# Title\n"),
		"file_type": "md",
	})
	if err == nil {
		t.Fatal("Invoke: want error for unsupported output_format, got nil")
	}
	if !strings.Contains(err.Error(), "output_format") {
		t.Errorf("error %q must mention output_format", err.Error())
	}
	if !strings.Contains(err.Error(), "markdown") && !strings.Contains(err.Error(), "md") {
		t.Errorf("error %q must mention the family", err.Error())
	}
}

// TestDispatch_TextPageMode_NoFileType pins the no-dispatch
// path. When the upstream inputs supply neither file_type nor
// file.name, the component degrades to text-page mode and
// emits output_format=text. This is the documented behavior for
// canvas-bound invocations that wire the binary directly without
// a family hint.
func TestDispatch_TextPageMode_NoFileType(t *testing.T) {
	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary": []byte("plain content\n"),
		"doc_id": "unknown",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["output_format"], "text"; got != want {
		t.Errorf("output_format = %v, want %v (text-page mode)", got, want)
	}
	pages, ok := out["pages"].([]schema.Page)
	if !ok || len(pages) == 0 {
		t.Fatalf("pages slice missing or empty: %T", out["pages"])
	}
}

// TestDispatch_SupportedFamilyFailure_HardErrors pins the agreed
// migration rule: once a supported family is identified, parser
// resolution/execution failures must surface as errors instead of
// silently degrading to text-page mode.
func TestDispatch_SupportedFamilyFailure_HardErrors(t *testing.T) {
	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	c := &ParserComponent{Param: param, Setups: setups}

	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("PDF payload as bytes (not a real PDF — stub test)\n"),
		"file_type": "pdf",
	})
	if err == nil {
		t.Fatal("Invoke: want error for supported family parse failure, got nil")
	}
	if !strings.Contains(err.Error(), "pdf") {
		t.Errorf("error %q must mention pdf", err.Error())
	}
}

// TestFileTypeFromInputs_ResolutionOrder pins the precedence
// rules documented on parser_dispatch.go:fileTypeFromInputs:
//
//  1. inputs["file_type"]  (explicit family hint)
//  2. inputs["file"].name  (filename in the file descriptor)
//  3. inputs["name"]       (last-resort filename)
//  4. FileTypeOTHER        (text-page mode)
func TestFileTypeFromInputs_ResolutionOrder(t *testing.T) {
	cases := []struct {
		name string
		in   map[string]any
		want string
	}{
		{"explicit pdf", map[string]any{"file_type": "pdf"}, "pdf"},
		{"explicit xls (binary)", map[string]any{"file_type": "xls"}, "xls"},
		{"explicit xlsx (OOXML)", map[string]any{"file_type": "xlsx"}, "xlsx"},
		{"explicit ppt (binary)", map[string]any{"file_type": "ppt"}, "ppt"},
		{"explicit pptx (OOXML)", map[string]any{"file_type": "pptx"}, "pptx"},
		{"explicit slides (family name)", map[string]any{"file_type": "slides"}, "pptx"},
		{"explicit spreadsheet (family name)", map[string]any{"file_type": "spreadsheet"}, "xlsx"},
		{"explicit markdown (family form)", map[string]any{"file_type": "markdown"}, "md"},
		{"file.name docx", map[string]any{"file": map[string]any{"name": "report.docx"}}, "docx"},
		{"name fallback md", map[string]any{"name": "notes.md"}, "md"},
		{"unrelated inputs", map[string]any{"binary": []byte("x"), "doc_id": "abc"}, "other"},
		{"unknown family hint", map[string]any{"file_type": "image/xyz"}, "other"},
		{"nil inputs", nil, "other"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := fileTypeFromInputs(tc.in)
			if string(got) != tc.want {
				t.Errorf("fileTypeFromInputs(%v) = %q, want %q", tc.in, got, tc.want)
			}
		})
	}
}

func TestResolveSlidesContainer(t *testing.T) {
	for _, tc := range []struct {
		hint, name string
		want       utility.FileType
	}{
		{"slides", "legacy.PPT", utility.FileTypePPT},
		{"SLIDES", "slides.pptx", utility.FileTypePPTX},
		{"slides", "untitled", utility.FileTypePPTX},
		{"slides", "wrong.docx", utility.FileTypePPTX},
		{"pptx", "legacy.ppt", utility.FileTypePPTX},
		{"ppt", "new.pptx", utility.FileTypePPT},
	} {
		in := map[string]any{"file_type": tc.hint, "file": map[string]any{"name": tc.name}}
		if got := resolveParserFileType(in, parserInputName(in, ""), defaultSetups()); got != tc.want {
			t.Errorf("hint %q filename %q: got %q, want %q", tc.hint, tc.name, got, tc.want)
		}
	}
}

// TestResolveOutputFormat_DefaultsAndWhitelist pins the two-layer
// behavior of resolveOutputFormat: it returns the setup's
// output_format when present (or "text" when absent), and
// rejects values not in the allowed_output_format list.
func TestResolveOutputFormat_DefaultsAndWhitelist(t *testing.T) {
	allowed := map[string][]string{
		"pdf":      {"json", "markdown"},
		"markdown": {"text", "json"},
	}
	cases := []struct {
		name    string
		setups  map[string]schema.ParserSetup
		family  string
		want    string
		wantErr bool
	}{
		{
			name:   "no setup → empty (text-page mode)",
			setups: nil,
			family: "pdf",
			want:   "",
		},
		{
			name:   "setup with output_format=json → json",
			setups: map[string]schema.ParserSetup{"pdf": {"output_format": "json"}},
			family: "pdf",
			want:   "json",
		},
		{
			name:   "setup with output_format=markdown → markdown",
			setups: map[string]schema.ParserSetup{"pdf": {"output_format": "markdown"}},
			family: "pdf",
			want:   "markdown",
		},
		{
			name:   "setup without output_format → default text",
			setups: map[string]schema.ParserSetup{"markdown": {}},
			family: "markdown",
			want:   "text",
		},
		{
			name: "audio defaults to structured transcription", setups: map[string]schema.ParserSetup{"audio": {}}, family: "audio", want: "json",
		},
		{
			name:    "pdf asking for html (not allowed) → reject",
			setups:  map[string]schema.ParserSetup{"pdf": {"output_format": "html"}},
			family:  "pdf",
			wantErr: true,
		},
		{
			name:   "family with no whitelist → accept setup value",
			setups: map[string]schema.ParserSetup{"video": {"output_format": "json"}},
			family: "video",
			want:   "json",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := resolveOutputFormat(tc.family, tc.setups, allowed)
			if tc.wantErr {
				if err == nil {
					t.Fatalf("want error, got nil (value=%q)", got)
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if got != tc.want {
				t.Errorf("got %q, want %q", got, tc.want)
			}
		})
	}
}

func TestConfigureParserFromSetups_UsesPythonFamilySetup(t *testing.T) {
	setups := defaultSetups()
	setups["pdf"]["pages"] = [][]int{{1, 2}, {4, 4}}
	got := &captureSetupConfigurer{}

	configureParserFromSetups(got, utility.FileTypePDF, setups)

	want := map[string]any(setups["pdf"])
	if !reflect.DeepEqual(got.setup, want) {
		t.Fatalf("ConfigureFromSetup got %+v, want %+v", got.setup, want)
	}
}

func TestDispatch_PDFUnsupportedParseMethod_HardErrors(t *testing.T) {
	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "CustomVLM"
	c := &ParserComponent{Param: param, Setups: setups}

	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "bad.pdf",
	})
	if err == nil {
		t.Fatal("Invoke: want error for unsupported PDF parse_method, got nil")
	}
	if !strings.Contains(err.Error(), "parse_method") || !strings.Contains(err.Error(), "tenant_id") {
		t.Fatalf("error = %q, want parse_method + tenant_id context", err.Error())
	}
}

func renderTestVisionPages(_ context.Context, _ []byte, _ [][]int, visit func(pdfVisionPage) error) error {
	for _, page := range []pdfVisionPage{
		{PageNumber: 1, WidthPts: 100, HeightPts: 200, ImageURL: "data:image/png;base64,aaa"},
		{PageNumber: 2, WidthPts: 120, HeightPts: 240, ImageURL: "data:image/png;base64,bbb"},
	} {
		if err := visit(page); err != nil {
			return err
		}
	}
	return nil
}

func TestDispatch_PDFVisionJSON_UsesTenantAwareModel(t *testing.T) {
	origPromptLoader := pdfVisionPromptLoader
	origRenderer := pdfVisionPageRenderer
	origResolver := pdfVisionModelResolver
	origInvoker := pdfVisionChatInvoker
	t.Cleanup(func() {
		pdfVisionPromptLoader = origPromptLoader
		pdfVisionPageRenderer = origRenderer
		pdfVisionModelResolver = origResolver
		pdfVisionChatInvoker = origInvoker
	})

	var prompts []string
	pdfVisionPromptLoader = func(name string) (string, error) {
		if name != "vision_llm_describe_prompt" {
			return "", fmt.Errorf("unexpected prompt %q", name)
		}
		return "Describe page {{ page }}.", nil
	}
	pdfVisionPageRenderer = renderTestVisionPages
	pdfVisionModelResolver = func(_ context.Context, _ *gorm.DB, tenantID string, modelID string) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
		if tenantID != "tenant-1" || modelID != "CustomVLM" {
			return nil, "", nil, fmt.Errorf("resolver got tenant/model %q/%q", tenantID, modelID)
		}
		return nil, "resolved-vlm", nil, nil
	}
	pdfVisionChatInvoker = func(_ context.Context, _ modelModule.ModelDriver, modelName string, messages []modelModule.Message, _ *modelModule.APIConfig) (*modelModule.ChatResponse, error) {
		if modelName != "resolved-vlm" {
			return nil, fmt.Errorf("modelName = %q, want resolved-vlm", modelName)
		}
		if len(messages) != 1 {
			return nil, fmt.Errorf("messages len = %d, want 1", len(messages))
		}
		content, ok := messages[0].Content.([]interface{})
		if !ok || len(content) != 2 {
			return nil, fmt.Errorf("content = %#v, want multimodal prompt+image", messages[0].Content)
		}
		block, ok := content[0].(map[string]any)
		if !ok {
			return nil, fmt.Errorf("content[0] = %T, want map[string]any", content[0])
		}
		prompt, _ := block["text"].(string)
		prompts = append(prompts, prompt)
		answer := "Transcribed " + prompt
		return &modelModule.ChatResponse{Answer: &answer}, nil
	}

	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "CustomVLM"
	setups["pdf"]["output_format"] = "json"
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "vision.pdf",
		"tenant_id": "tenant-1",
	})
	if err == nil {
		jsonItems, ok := out["json"].([]map[string]any)
		if !ok || len(jsonItems) != 2 {
			t.Fatalf("json payload = %#v, want 2 items", out["json"])
		}
		if got, want := jsonItems[0]["page_number"], 1; got != want {
			t.Fatalf("json[0].page_number = %v, want %v", got, want)
		}
		if positions, ok := jsonItems[0]["_pdf_positions"].([][]any); !ok || len(positions) != 1 {
			t.Fatalf("json[0]._pdf_positions = %#v, want one normalized page box", jsonItems[0]["_pdf_positions"])
		}
		if file, ok := out["file"].(map[string]any); !ok || file["parse_method"] != "CustomVLM" || file["page_count"] != 2 {
			t.Fatalf("file metadata = %#v, want parse_method/page_count", out["file"])
		}
		if len(prompts) != 2 || !strings.Contains(prompts[0], "page 1") || !strings.Contains(prompts[1], "page 2") {
			t.Fatalf("prompts = %#v, want rendered page-specific prompts", prompts)
		}
		return
	}
	t.Fatalf("Invoke: %v", err)
}

func TestDispatch_PDFVisionJSON_PreservesEmptyPages(t *testing.T) {
	origPromptLoader := pdfVisionPromptLoader
	origRenderer := pdfVisionPageRenderer
	origResolver := pdfVisionModelResolver
	origInvoker := pdfVisionChatInvoker
	t.Cleanup(func() {
		pdfVisionPromptLoader = origPromptLoader
		pdfVisionPageRenderer = origRenderer
		pdfVisionModelResolver = origResolver
		pdfVisionChatInvoker = origInvoker
	})

	pdfVisionPromptLoader = func(string) (string, error) { return "Describe page {{ page }}.", nil }
	pdfVisionPageRenderer = renderTestVisionPages
	pdfVisionModelResolver = func(context.Context, *gorm.DB, string, string) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
		return nil, "resolved-vlm", nil, nil
	}
	call := 0
	pdfVisionChatInvoker = func(_ context.Context, _ modelModule.ModelDriver, _ string, _ []modelModule.Message, _ *modelModule.APIConfig) (*modelModule.ChatResponse, error) {
		call++
		answer := ""
		if call == 1 {
			answer = "First page"
		}
		return &modelModule.ChatResponse{Answer: &answer}, nil
	}

	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "CustomVLM"
	setups["pdf"]["output_format"] = "json"
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "vision.pdf",
		"tenant_id": "tenant-1",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	jsonItems, ok := out["json"].([]map[string]any)
	if !ok || len(jsonItems) != 2 {
		t.Fatalf("json payload = %#v, want 2 items", out["json"])
	}
	if got := jsonItems[1]["text"]; got != "" {
		t.Fatalf("json[1].text = %#v, want empty string placeholder", got)
	}
}

func TestDispatch_PDFMinerUMarkdown_UsesConfiguredBackend(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/file_parse":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":{"task_id":"task-3"}}`))
		case r.Method == http.MethodGet && r.URL.Path == "/tasks/task-3/result":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"results":{"doc":{"md_content":"# Title\n\nBody\n"}}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "MinerU"
	setups["pdf"]["output_format"] = "markdown"
	setups["pdf"]["mineru_apiserver"] = server.URL
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "sample.pdf",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["output_format"], "markdown"; got != want {
		t.Fatalf("output_format = %v, want %v", got, want)
	}
	md, ok := out["markdown"].(string)
	if !ok || !strings.Contains(md, "Title") {
		t.Fatalf("markdown payload = %#v, want Title content", out["markdown"])
	}
}

func TestDispatch_PDFPaddleOCRMarkdown_UsesConfiguredBackend(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/layout-parsing" {
			http.NotFound(w, r)
			return
		}
		if got, want := r.Header.Get("Authorization"), "Bearer paddle-secret"; got != want {
			t.Errorf("Authorization = %q, want %q", got, want)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"errorCode":0,"result":{"layoutParsingResults":[{"markdown":{"text":"# Paddle Title\n\nPaddle body.\n"}}]}}`))
	}))
	defer server.Close()

	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "PaddleOCR"
	setups["pdf"]["output_format"] = "markdown"
	setups["pdf"]["paddleocr_base_url"] = server.URL
	setups["pdf"]["paddleocr_api_key"] = "paddle-secret"
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "sample.pdf",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["output_format"], "markdown"; got != want {
		t.Fatalf("output_format = %v, want %v", got, want)
	}
	md, ok := out["markdown"].(string)
	if !ok || !strings.Contains(md, "Paddle Title") {
		t.Fatalf("markdown payload = %#v, want Paddle Title content", out["markdown"])
	}
}

func TestDispatch_PDFDoclingMarkdown_UsesConfiguredBackend(t *testing.T) {
	var requestCount int
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requestCount++
		if got, want := r.Header.Get("Authorization"), "Bearer doc-secret"; got != want {
			t.Errorf("Authorization = %q, want %q", got, want)
			return
		}
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/v1/convert/source" && requestCount == 1:
			w.WriteHeader(http.StatusUnprocessableEntity)
			_, _ = w.Write([]byte(`{"detail":"chunking unsupported"}`))
		case r.Method == http.MethodPost && r.URL.Path == "/v1alpha/convert/source" && requestCount == 2:
			w.WriteHeader(http.StatusUnprocessableEntity)
			_, _ = w.Write([]byte(`{"detail":"chunking unsupported"}`))
		case r.Method == http.MethodPost && r.URL.Path == "/v1/convert/source" && requestCount == 3:
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"document":{"md_content":"# Docling Title\n\nDocling body.\n"}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "Docling"
	setups["pdf"]["output_format"] = "markdown"
	setups["pdf"]["docling_server_url"] = server.URL
	setups["pdf"]["docling_api_key"] = "doc-secret"
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "sample.pdf",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["output_format"], "markdown"; got != want {
		t.Fatalf("output_format = %v, want %v", got, want)
	}
	md, ok := out["markdown"].(string)
	if !ok || !strings.Contains(md, "Docling Title") {
		t.Fatalf("markdown payload = %#v, want Docling Title content", out["markdown"])
	}
	if got, want := requestCount, 3; got != want {
		t.Fatalf("requestCount = %d, want %d", got, want)
	}
}

func TestDispatch_PDFOpenDataLoaderMarkdown_UsesConfiguredBackend(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/v1/convert/file" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"json_doc":null,"md_text":"# ODL Title\n\nODL body.\n"}`))
	}))
	defer server.Close()

	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "OpenDataLoader"
	setups["pdf"]["output_format"] = "markdown"
	setups["pdf"]["opendataloader_apiserver"] = server.URL
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "sample.pdf",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	md, ok := out["markdown"].(string)
	if !ok || !strings.Contains(md, "ODL Title") {
		t.Fatalf("markdown payload = %#v, want ODL Title", out["markdown"])
	}
}

func TestDispatch_PDFSoMarkMarkdown_UsesConfiguredBackend(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/parse/async":
			_, _ = w.Write([]byte(`{"code":0,"data":{"task_id":"task-4"}}`))
		case "/parse/async_check":
			_, _ = w.Write([]byte(`{"code":0,"data":{"status":"SUCCESS","result":{"outputs":{"json":{"pages":[{"blocks":[{"type":"title","content":"SoMark Title","title_level":1},{"type":"text","content":"Body"}]}]}}}}}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()

	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "SoMark"
	setups["pdf"]["output_format"] = "markdown"
	setups["pdf"]["somark_base_url"] = server.URL
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "sample.pdf",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	md, ok := out["markdown"].(string)
	if !ok || !strings.Contains(md, "SoMark Title") {
		t.Fatalf("markdown payload = %#v, want SoMark Title", out["markdown"])
	}
}

func TestDispatch_PDFTCADPMarkdown_UsesConfiguredBackend(t *testing.T) {
	zipPayload := tcadpZipFixtureForComponent(t)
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

	param := schema.ParserParam{}.Defaults()
	setups := defaultSetups()
	setups["pdf"]["parse_method"] = "TCADP parser"
	setups["pdf"]["output_format"] = "markdown"
	setups["pdf"]["tcadp_apiserver"] = server.URL
	c := &ParserComponent{Param: param, Setups: setups}

	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"binary":    []byte("%PDF-1.4"),
		"file_type": "pdf",
		"name":      "sample.pdf",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	md, ok := out["markdown"].(string)
	if !ok || !strings.Contains(md, "Hello TCADP") {
		t.Fatalf("markdown payload = %#v, want Hello TCADP", out["markdown"])
	}
}

func tcadpZipFixtureForComponent(t *testing.T) []byte {
	t.Helper()
	var buf bytes.Buffer
	writer := zip.NewWriter(&buf)
	f1, err := writer.Create("result.md")
	if err != nil {
		t.Fatalf("Create md: %v", err)
	}
	_, _ = f1.Write([]byte("Hello TCADP"))
	if err := writer.Close(); err != nil {
		t.Fatalf("Close zip: %v", err)
	}
	return buf.Bytes()
}
func TestDispatch_InvalidBinaryFails(t *testing.T) {
	c := &ParserComponent{Param: schema.ParserParam{}.Defaults(), Setups: defaultSetups()}
	for _, format := range []string{"pdf", "docx", "pptx", "xlsx"} {
		out, err := c.Invoke(context.Background(), nil, map[string]any{"binary": []byte("invalid file"), "file_type": format})
		if err == nil || out != nil {
			t.Errorf("%s: invalid data accepted: %#v", format, out)
		}
	}
}

func TestDispatch_PDFScopedCredentialsCannotOverrideWorker(t *testing.T) {
	ctx := WithTaskDocument(t.Context(), "reader", "kb", "doc", nil)
	for _, key := range []string{"docling_server_url", "somark_api_key", "paddleocr_base_url", "tcadp_apiserver", "opendataloader_api_key", "mineru_apiserver"} {
		setups := defaultSetups()
		setups["pdf"][key] = "untrusted"
		if _, handled, err := maybeDispatchPDFVision(ctx, nil, utility.FileTypePDF, "sample.pdf", nil, nil, setups); err == nil || !handled || strings.Contains(err.Error(), "untrusted") {
			t.Fatalf("%s override not rejected cleanly: %v", key, err)
		}
	}
}

func TestDispatch_PDFVisionNoPartialOutputOnFailure(t *testing.T) {
	oldRenderer, oldResolver, oldInvoker := pdfVisionPageRenderer, pdfVisionModelResolver, pdfVisionChatInvoker
	t.Cleanup(func() {
		pdfVisionPageRenderer, pdfVisionModelResolver, pdfVisionChatInvoker = oldRenderer, oldResolver, oldInvoker
	})
	pdfVisionPageRenderer = renderTestVisionPages
	pdfVisionModelResolver = func(context.Context, *gorm.DB, string, string) (modelModule.ModelDriver, string, *modelModule.APIConfig, error) {
		return nil, "vision", nil, nil
	}
	calls := 0
	pdfVisionChatInvoker = func(context.Context, modelModule.ModelDriver, string, []modelModule.Message, *modelModule.APIConfig) (*modelModule.ChatResponse, error) {
		calls++
		text := "page one"
		if calls == 2 {
			return nil, fmt.Errorf("controlled failure")
		}
		return &modelModule.ChatResponse{Answer: &text}, nil
	}
	result, err := dispatchPDFVision(t.Context(), nil, "sample.pdf", nil, "tenant", "vision", schema.ParserSetup{"output_format": "markdown"})
	if err == nil || result.Markdown != "" || result.JSON != nil || calls != 2 {
		t.Fatalf("partial result after model failure: %v, %v", result, err)
	}
}

func TestDispatchDOCXSections(t *testing.T) {
	var buf bytes.Buffer
	z := zip.NewWriter(&buf)
	for name, data := range map[string]string{
		"[Content_Types].xml": `<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>`,
		"_rels/.rels":         `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>`,
		"word/document.xml": `<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
        <w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Before</w:t></w:r></w:p>
        <w:p><w:r><w:drawing><a:blip r:embed="rId2"/></w:drawing></w:r></w:p>
        <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Table</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>`,
		"word/_rels/document.xml.rels": `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/img.png"/></Relationships>`,
		"word/media/img.png":           "one",
	} {
		w, err := z.Create(name)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = w.Write([]byte(data)); err != nil {
			t.Fatal(err)
		}
	}
	if err := z.Close(); err != nil {
		t.Fatal(err)
	}
	driver := &docxTestModel{}
	ctx := bindDOCXTestModel(t, driver)
	inputs := map[string]any{"name": "report.docx", "binary": buf.Bytes()}
	invoke := func(config map[string]any) (map[string]any, error) {
		c, err := NewParserComponent(config)
		if err != nil {
			return nil, err
		}
		return c.Invoke(ctx, nil, inputs)
	}
	out, err := invoke(nil)
	if err != nil || out["output_format"] != "json" || out["markdown"] != nil {
		t.Fatalf("docx: %#v %v", out, err)
	}
	items := out["json"].([]map[string]any)
	pages := out["pages"].([]schema.Page)
	file := out["file"].(map[string]any)
	if len(items) != 3 || len(pages) != 3 || file["name"] != "report.docx" || len(file["figures"].([]map[string]any)) != 1 || driver.calls.Load() != 1 {
		t.Fatalf("output %+v, calls=%d", out, driver.calls.Load())
	}
	for i, kind := range []string{"text", "image", "table"} {
		if items[i]["doc_type_kwd"] != kind || pages[i]["doc_type_kwd"] != kind || pages[i]["page_number"] != i || pages[i]["text"] != items[i]["text"] {
			t.Errorf("item %d: %v %v", i, pages[i], items[i])
		}
	}
	if pages[0]["ck_type"] != "heading" || pages[1]["image"] != "b25l" || pages[1]["text"] != "First" || !strings.Contains(pages[2]["text"].(string), "<td>Table</td>") {
		t.Errorf("typed pages: %v", pages)
	}
	flat, err := invoke(map[string]any{"docx": map[string]any{"flatten_media_to_text": true}})
	if err != nil || flat["json"].([]map[string]any)[1]["doc_type_kwd"] != "text" || driver.calls.Load() != 1 {
		t.Errorf("flattened %+v %v", flat, err)
	}
	md, err := invoke(map[string]any{"setups": map[string]any{"docx": map[string]any{"output_format": "markdown"}}})
	if err != nil || md["output_format"] != "markdown" || md["json"] != nil || !strings.Contains(md["markdown"].(string), "First") || driver.calls.Load() != 2 {
		t.Errorf("markdown %+v %v", md, err)
	}
	if out, err = invoke(map[string]any{"docx": map[string]any{"output_format": "html"}}); err == nil || out != nil {
		t.Error("unsupported output accepted")
	}
}

func TestDispatchMediaFamilySettings(t *testing.T) {
	for _, tc := range []struct {
		kind                  utility.FileType
		family, alias, suffix string
	}{
		{utility.FileTypeVISUAL, "image", "picture", "apng"},
		{utility.FileTypeAURAL, "audio", "aural", "opus"},
		{utility.FileTypeVIDEO, "video", "video", "mov"},
		{utility.FileTypeEMAIL, "email", "email", "msg"},
	} {
		t.Run(tc.family, func(t *testing.T) {
			params := map[string]any{
				"image": map[string]any{"lang": "zh"},
				"audio": map[string]any{"vlm": map[string]any{"llm_id": "speech"}},
				"email": map[string]any{"fields": []string{"body"}},
				"video": map[string]any{"prompt": "describe"},
			}
			target := params[tc.family].(map[string]any)
			target["suffix"] = []string{tc.suffix}
			target["output_format"] = "bad"
			params["allowed_output_format"] = map[string]any{tc.family: []any{"text", "json"}}
			instance, err := NewParserComponent(params)
			if err != nil {
				t.Fatal(err)
			}
			parser := instance.(*ParserComponent)
			if family := pythonFamilyName(string(tc.kind)); family != tc.family {
				t.Fatalf("unexpected family %q", family)
			}
			if _, ok := (schema.ParserParam{}).Defaults().AllowedOutputFormat[tc.family]; !ok {
				t.Fatal("missing default format policy")
			}
			for _, input := range []map[string]any{
				{"name": "sample." + tc.suffix},
				{"name": "sample.pdf", "file_type": tc.alias},
				{"name": "sample.pdf", "file_type": string(tc.kind)},
				{"name": "sample.txt", "file": map[string]any{"name": "sample." + tc.suffix}},
			} {
				ft := resolveParserFileType(input, "", parser.Setups)
				if ft != tc.kind {
					t.Fatalf("%v selected %v", input, ft)
				}
				var receiver captureSetupConfigurer
				configureParserFromSetups(&receiver, ft, parser.Setups)
				for key, value := range target {
					if !reflect.DeepEqual(receiver.setup[key], value) {
						t.Fatalf("%s: wrong setup %v", key, receiver.setup)
					}
				}
				input["binary"] = []byte("content")
				if out, err := parser.Invoke(t.Context(), nil, input); err == nil || out != nil || !strings.Contains(err.Error(), "output_format") || !strings.Contains(err.Error(), tc.family) {
					t.Fatalf("family policy not applied before dispatch: %v %v", out, err)
				}
			}
		})
	}
}

func TestDispatchHTMLAndMarkdownParserSettings(t *testing.T) {
	for _, on := range []bool{true, false} {
		for _, family := range []string{"html", "markdown"} {
			name, source := "doc.html", `<html><head><title>hidden</title></head><body><div role="banner">Logo</div><h1>目录</h1><p>第一章简介</p><p>第二章大纲</p><h1>第一章简介</h1>正文<footer>Copyright</footer></body></html>`
			if family == "markdown" {
				name, source = "doc.md", "| Key | Value |\n| --- | --- |\n| alpha | beta |\n\n![x](data:image/png;base64,YWJj)"
			}
			c, err := NewParserComponent(map[string]any{family: map[string]any{"remove_header_footer": on, "remove_toc": on, "flatten_media_to_text": on, "output_format": "json"}})
			if err != nil {
				t.Fatal(err)
			}
			out, err := c.Invoke(t.Context(), nil, map[string]any{"name": name, "binary": []byte(source)})
			if err != nil {
				t.Fatal(err)
			}
			items := out["json"].([]map[string]any)
			if family == "html" {
				if on && (len(items) != 2 || items[0]["ck_type"] != "heading" || items[0]["text"] != "第一章简介" || items[1]["text"] != "正文") || !on && (len(items) != 7 || items[0]["text"] != "Logo" || items[6]["text"] != "Copyright") {
					t.Errorf("html on=%v: %#v", on, items)
				}
			} else {
				table, image := "table", "image"
				if on {
					table, image = "text", "text"
				}
				if len(items) != 2 || items[0]["doc_type_kwd"] != table || items[1]["doc_type_kwd"] != image || items[1]["image"] != "YWJj" {
					t.Errorf("markdown on=%v: %#v", on, items)
				}
			}
		}
	}
}

func TestDispatchSlidesRejectsTaskCredentials(t *testing.T) {
	t.Setenv("TCADP_APISERVER", "")
	db := documentComponentDB(t, "")
	for _, q := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text, tenant_id text, permission text, created_by text, status text)",
		"INSERT INTO t_ai_knowledgebases VALUES('kb','tenant','team','owner','1')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,status text,role text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','reader','1','normal')",
	} {
		if err := db.Exec(q).Error; err != nil {
			t.Fatal(err)
		}
	}
	store := withMemoryStorage(t)
	ctx := WithTaskDocument(t.Context(), "reader", "kb", "doc", nil)
	docID, fallback, status := "doc", "fallback", "1"
	if err := db.Create(&entity.Document{ID: docID, KbID: "kb", Location: &fallback, Status: &status, ParserConfig: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	if err := store.Put(t.Context(), "kb", fallback, []byte("previous")); err != nil {
		t.Fatal(err)
	}

	for _, field := range []string{"tcadp_apiserver", "tcadp_api_key"} {
		instance, err := NewParserComponent(map[string]any{"slides": map[string]any{"parse_method": "tcadp parser", field: "untrusted", "output_format": "json"}})
		if err != nil {
			t.Fatal(err)
		}
		for _, name := range []string{"deck.ppt", "deck.pptx"} {
			_, err := instance.Invoke(ctx, db, map[string]any{"doc_id": docID, "name": name})
			if err == nil || !strings.Contains(err.Error(), "scoped slides") || strings.Contains(err.Error(), "untrusted") {
				t.Fatalf("%s %s: %v", name, field, err)
			}
		}
	}
}

func TestDispatchSlidesTCADP(t *testing.T) {
	body := tcadpZipFixtureForComponent(t)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			fmt.Fprintf(w, "{\"DocumentRecognizeResultUrl\":\"http://%s/zip\"}", r.Host)
			return
		}
		_, _ = w.Write(body)
	}))
	defer server.Close()
	c, err := NewParserComponent(map[string]any{"slides": map[string]any{"output_format": "json", "parse_method": "tcadp parser", "tcadp_apiserver": server.URL}})
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"deck.ppt", "deck.pptx"} {
		got, err := c.Invoke(t.Context(), nil, map[string]any{"name": name, "file_type": "slides", "binary": []byte("document")})
		if err != nil {
			t.Fatal(err)
		}
		rows, _ := got["json"].([]map[string]any)
		if len(rows) != 1 || rows[0]["text"] != "Hello TCADP" || rows[0]["positions"] != nil {
			t.Fatalf("%s: %#v", name, got)
		}
	}
}
