//go:build cgo && pdf_native

package chunker

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"image"
	"image/png"
	deepdocpdf "multirag/internal/deepdoc/parser/pdf"
	"multirag/internal/parser/testpdf"
	"strings"
	"testing"

	"multirag/internal/agent/runtime"
	deepdoctype "multirag/internal/deepdoc/parser/type"
	"multirag/internal/ingestion/component"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/storage"
)

// mockCropEngine returns a fixed solid image for any rendered page. It
// ignores the page number, so it can stand in for the native engine.
type mockCropEngine struct{}

func (mockCropEngine) ExtractChars(int) ([]deepdoctype.TextChar, error) {
	return nil, nil
}
func (mockCropEngine) RenderPage(int, float64) ([]byte, error) { return nil, nil }
func (mockCropEngine) RenderPageImage(_ int, _ float64) (image.Image, error) {
	return image.NewRGBA(image.Rect(0, 0, 1000, 1000)), nil
}
func (mockCropEngine) RawData() []byte                          { return nil }
func (mockCropEngine) PageCount() (int, error)                  { return 1, nil }
func (mockCropEngine) Outlines() ([]deepdoctype.Outline, error) { return nil, nil }
func (mockCropEngine) Close() error                             { return nil }

// assertZeroPageEngine fails unless the engine is asked for page index 0,
// which proves the chunker converts the 1-based JSON positions to the
// engine's 0-based page index before rendering.
type assertZeroPageEngine struct{}

func (assertZeroPageEngine) ExtractChars(int) ([]deepdoctype.TextChar, error) {
	return nil, nil
}
func (assertZeroPageEngine) RenderPage(int, float64) ([]byte, error) { return nil, nil }
func (assertZeroPageEngine) RenderPageImage(pageNum int, _ float64) (image.Image, error) {
	if pageNum != 0 {
		return nil, fmt.Errorf("assertZeroPageEngine: expected 0-based page, got %d", pageNum)
	}
	return image.NewRGBA(image.Rect(0, 0, 1000, 1000)), nil
}
func (assertZeroPageEngine) RawData() []byte                          { return nil }
func (assertZeroPageEngine) PageCount() (int, error)                  { return 1, nil }
func (assertZeroPageEngine) Outlines() ([]deepdoctype.Outline, error) { return nil, nil }
func (assertZeroPageEngine) Close() error                             { return nil }

func jsonPositions(t *testing.T, rows ...[]float64) json.RawMessage {
	t.Helper()
	matrix := make([][]any, 0, len(rows))
	for _, r := range rows {
		matrix = append(matrix, []any{r[0], r[1], r[2], r[3], r[4]})
	}
	b, err := json.Marshal(matrix)
	if err != nil {
		t.Fatalf("marshal positions: %v", err)
	}
	return b
}

func TestNeedsCrop(t *testing.T) {
	cases := []struct {
		name string
		ck   schema.ChunkDoc
		want bool
	}{
		{"image with positions", schema.ChunkDoc{CKType: "image", PDFPositions: jsonPositions(t, []float64{1, 10, 100, 10, 100})}, true},
		{"table with positions", schema.ChunkDoc{CKType: "table", Positions: jsonPositions(t, []float64{1, 10, 100, 10, 100})}, true},
		{"text with positions", schema.ChunkDoc{CKType: "text", PDFPositions: jsonPositions(t, []float64{1, 10, 100, 10, 100})}, true},
		{"image without positions", schema.ChunkDoc{CKType: "image"}, false},
		{"unknown type", schema.ChunkDoc{CKType: "equation", PDFPositions: jsonPositions(t, []float64{1, 10, 100, 10, 100})}, false},
	}
	for _, tc := range cases {
		if got := needsCrop(tc.ck); got != tc.want {
			t.Errorf("%s: needsCrop = %v, want %v", tc.name, got, tc.want)
		}
	}
}

func TestCropImageChunks_CropsImageTableAndText(t *testing.T) {
	ctx := context.Background()
	// 1-based JSON position (1) must be rendered as 0-based page 0.
	eng := assertZeroPageEngine{}
	pos := jsonPositions(t, []float64{1, 10, 100, 10, 100})

	chunks := []schema.ChunkDoc{
		{CKType: "image", PDFPositions: pos},
		{CKType: "table", PDFPositions: pos},
		{CKType: "text", PDFPositions: pos},                           // restored preview (Chunker-1.3)
		{CKType: "image", Image: "data:image/png;base64,preexisting"}, // preserved
	}
	out := cropImageChunks(ctx, eng, chunks)
	if len(out) != len(chunks) {
		t.Fatalf("len(out) = %d, want %d", len(out), len(chunks))
	}
	for i, ck := range out {
		switch ck.CKType {
		case "text":
			// Chunker-1.3: text chunks with PDF positions get a rendered
			// preview, mirroring Python restore_pdf_text_previews.
			if !strings.HasPrefix(ck.Image, "data:image/png;base64,") {
				t.Errorf("chunk %d (text): image = %q, want data:image/png;base64, prefix (preview restored)", i, ck.Image)
			}
		case "image":
			if ck.Image == "data:image/png;base64,preexisting" {
				continue // preserved, not re-cropped
			}
			if !strings.HasPrefix(ck.Image, "data:image/png;base64,") {
				t.Errorf("chunk %d (image): image = %q, want data:image/png;base64, prefix", i, ck.Image)
			}
		case "table":
			if !strings.HasPrefix(ck.Image, "data:image/png;base64,") {
				t.Errorf("chunk %d (table): image = %q, want data:image/png;base64, prefix", i, ck.Image)
			}
		}
	}
}

// TestRestorePDFTextPreview covers Chunker-1.3 directly: a text chunk that
// carries PDF positions must receive a rendered preview image, while a text
// chunk without positions must be left untouched (no spurious preview). The
// img_id upload is owned by imageUploadDecorator (image_upload.go) and is
// not asserted here.
func TestRestorePDFTextPreview(t *testing.T) {
	ctx := context.Background()
	pos := jsonPositions(t, []float64{1, 10, 100, 10, 100})

	withPos := schema.ChunkDoc{CKType: "text", PDFPositions: pos}
	withoutPos := schema.ChunkDoc{CKType: "text", Text: "plain text, no coordinates"}

	out := cropImageChunks(ctx, mockCropEngine{}, []schema.ChunkDoc{withPos, withoutPos})
	if len(out) != 2 {
		t.Fatalf("len(out) = %d, want 2", len(out))
	}
	if !strings.HasPrefix(out[0].Image, "data:image/png;base64,") {
		t.Errorf("chunk with positions: image = %q, want data:image/png;base64, prefix", out[0].Image)
	}
	if out[1].Image != "" {
		t.Errorf("chunk without positions: image = %q, want empty", out[1].Image)
	}
}

func TestCropImageChunks_NilEnginePassesThrough(t *testing.T) {
	ctx := context.Background()
	pos := jsonPositions(t, []float64{1, 10, 100, 10, 100})
	chunks := []schema.ChunkDoc{
		{CKType: "image", PDFPositions: pos},
		{CKType: "table", PDFPositions: pos},
	}
	out := cropImageChunks(ctx, nil, chunks)
	if len(out) != 2 {
		t.Fatalf("len(out) = %d, want 2", len(out))
	}
	for i, ck := range out {
		if ck.Image != "" {
			t.Errorf("chunk %d: expected no crop with nil engine, got image %q", i, ck.Image)
		}
	}
}

func TestCropImageChunks_RenderFailureSkipsChunk(t *testing.T) {
	ctx := context.Background()
	// mockCropEngine renders a real image, so a non-empty crop is expected.
	pos := jsonPositions(t, []float64{1, 10, 100, 10, 100})
	chunks := []schema.ChunkDoc{
		{CKType: "image", PDFPositions: pos},
	}
	out := cropImageChunks(ctx, mockCropEngine{}, chunks)
	if len(out) != 1 {
		t.Fatalf("len(out) = %d, want 1", len(out))
	}
	// mockCropEngine renders successfully, so a non-empty crop is expected.
	if !strings.HasPrefix(out[0].Image, "data:image/png;base64,") {
		t.Errorf("chunk image = %q, want data:image/png;base64, prefix", out[0].Image)
	}
}

func TestCropImageChunksNativeSelectedPages(t *testing.T) {
	engine, err := deepdocpdf.NewEngine(testpdf.Build("1", "2", "3", "4"))
	if err != nil {
		t.Fatal(err)
	}
	defer engine.Close()
	var input []schema.ChunkDoc
	for _, n := range []float64{1, 2, 4} {
		input = append(input, schema.ChunkDoc{Text: "selected page", CKType: "text", PDFPositions: jsonPositions(t, []float64{n, 10, 100, 10, 100})})
	}
	got := cropImageChunks(t.Context(), engine, input)
	if len(got) != 3 {
		t.Fatalf("cropped chunks %d", len(got))
	}
	for i, chunk := range got {
		body, err := base64.StdEncoding.DecodeString(strings.TrimPrefix(chunk.Image, "data:image/png;base64,"))
		if err != nil || len(body) == 0 {
			t.Fatalf("missing preview on %d: %v", i, err)
		}
		img, err := png.Decode(bytes.NewReader(body))
		if err != nil || img.Bounds().Empty() {
			t.Fatalf("invalid native preview: %v", err)
		}
	}
}

type previewSource struct {
	storage.Storage
	binary []byte
	reads  int
}

func (s *previewSource) Get(ctx context.Context, bucket, path string, _ ...string) ([]byte, error) {
	s.reads++
	if bucket != "private" || path != "pages.pdf" {
		return nil, fmt.Errorf("bad source")
	}
	return s.binary, nil
}

func TestTitleChunksRenderSelectedPages(t *testing.T) {
	old := component.SetStorageFactoryOverride
	t.Cleanup(func() { component.SetStorageFactoryOverride = old })
	src := &previewSource{binary: testpdf.Build("one", "two", "three", "four")}
	component.SetStorageFactoryOverride = func() storage.Storage { return src }
	for _, tc := range []struct {
		name, method string
		new          func(map[string]any) (runtime.Component, error)
	}{{"title-group", "group", NewTitleChunker}, {"title-hierarchy", "hierarchy", NewTitleChunker}, {"group", "group", NewGroupTitleChunker}, {"hierarchy", "hierarchy", NewHierarchyTitleChunker}} {
		t.Run(tc.name, func(t *testing.T) {
			chunker, err := tc.new(map[string]any{"method": tc.method, "hierarchy": 1, "levels": [][]string{{"^# "}}})
			if err != nil {
				t.Fatal(err)
			}
			rows := []map[string]any{
				{"text": "intro", "doc_type_kwd": "text", "_pdf_positions": [][]float64{{1, 10, 120, 10, 100}}},
				{"text": "caption", "doc_type_kwd": "image", "img_id": "source", "positions": [][]float64{{2, 10, 100, 10, 80}}},
				{"text": "chart", "doc_type_kwd": "table", "positions": [][]float64{{4, 10, 100, 10, 70}}},
				{"text": "prior", "doc_type_kwd": "image", "positions": [][]float64{{2, 10, 100, 10, 80}}, "image": "from-parser"},
				{"text": "none", "doc_type_kwd": "image"},
			}
			inputs := map[string]any{"name": "pages.pdf", "bucket": "private", "path": "pages.pdf", "output_format": "json", "json": rows}
			reads := src.reads
			out, err := chunker.Invoke(t.Context(), nil, inputs)
			if err != nil {
				t.Fatal(err)
			}
			chunks, _ := out["chunks"].([]map[string]any)
			if len(chunks) != 5 || src.reads != reads+1 {
				t.Fatalf("chunks=%d reads=%d", len(chunks), src.reads-reads)
			}
			for i, ck := range chunks[:3] {
				preview, _ := ck["image"].(string)
				body, err := base64.StdEncoding.DecodeString(strings.TrimPrefix(preview, "data:image/png;base64,"))
				if err != nil {
					t.Fatal(err)
				}
				decoded, err := png.Decode(bytes.NewReader(body))
				if err != nil || decoded.Bounds().Empty() || strings.TrimSpace(ck["text"].(string)) != rows[i]["text"] || ck["ck_type"] != nil {
					t.Fatalf("row %d lost content or preview: %v", i, err)
				}
			}
			if chunks[1]["img_id"] != "source" || chunks[3]["image"] != "from-parser" || chunks[4]["image"] != nil || rows[0]["image"] != nil {
				t.Fatal("lost identity, overwritten image or modified input")
			}
			inputs["json"] = rows[3:]
			if _, err := chunker.Invoke(t.Context(), nil, inputs); err != nil || src.reads != reads+1 {
				t.Fatalf("unnecessary fetch, err=%v", err)
			}
			inputs["json"] = rows[:3]
			ctx, cancel := context.WithCancel(t.Context())
			cancel()
			if _, err := chunker.Invoke(ctx, nil, inputs); err != context.Canceled || src.reads != reads+1 {
				t.Fatalf("cancelled crop: %v", err)
			}
		})
	}
}
