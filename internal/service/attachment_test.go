package service

import (
	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"image"
	"image/png"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/parser/parser"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
)

func TestFileServiceUploadInfoScratch(t *testing.T) {
	t.Setenv("MAX_FILE_NUM_PER_USER", "")
	f := scratch.New(t)
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { factory.SetStorage(old) })
	service := NewAttachmentService()
	files := agentUploadFileHeaders(t, "one", "two")
	infos, err := service.UploadInfos(t.Context(), f.Prefix, files)
	if err != nil || len(infos) != 2 {
		t.Fatal(infos, err)
	}
	attachments := []map[string]any{}
	for i, info := range infos {
		if info.Size != 3 || info.CreatedBy != f.Prefix || info.MIMEType != "text/plain" {
			t.Fatal(info)
		}
		f.ReadObject(t, f.Prefix+"-downloads", info.ID, []byte([]string{"one", "two"}[i]))
		attachments = append(attachments, map[string]any{"id": info.ID, "created_by": info.CreatedBy, "created_at": info.CreatedAt, "name": info.Name, "mime_type": info.MIMEType})
	}
	if text, images, err := service.GetFileContents(t.Context(), f.Prefix, attachments, false); err != nil || len(images) != 0 || !reflect.DeepEqual(text, []string{"one", "two"}) {
		t.Fatal(text, images, err)
	}
	if _, _, err := service.GetFileContents(t.Context(), "other", attachments, false); !errors.Is(err, ErrAgentFileUnavailable) {
		t.Fatal(err)
	}
	file := attachments[0]
	delete(file, "created_at")
	text, _, err := service.GetFileContents(t.Context(), f.Prefix, attachments, false)
	if err != nil || !reflect.DeepEqual(text, []string{"one", "two"}) {
		t.Fatal(text, err)
	}
	for key, invalid := range map[string]any{"id": strings.Repeat("f", 32), "created_by": "other", "name": "other.txt", "mime_type": "image/png"} {
		original := file[key]
		file[key] = invalid
		if data, images, err := service.GetFileContents(t.Context(), f.Prefix, attachments, false); !errors.Is(err, ErrAgentFileUnavailable) || len(data)+len(images) > 0 {
			t.Fatalf("invalid %s returned content or unexpected error: %v", key, err)
		}
		file[key] = original
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, _, err := service.GetFileContents(ctx, f.Prefix, attachments, false); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	before := f.ObjectKeys(t)
	f.Store.PutFailure = true
	if _, err := service.UploadInfos(t.Context(), f.Prefix, files); err == nil {
		t.Fatal("lost acknowledgement accepted")
	}
	if got := f.ObjectKeys(t); !reflect.DeepEqual(got, before) {
		t.Fatal("failed batch changed stored attachments", got)
	}
	f.Journal.Event("runtime-upload-readback", map[string]any{"owner": f.Prefix, "objects": before, "compensated": true})
}

func TestFileServiceUploadFromURL(t *testing.T) {
	t.Setenv("MAX_FILE_NUM_PER_USER", "")
	for _, raw := range []string{"file:///secret", "http://127.0.0.1/test", "http://10.1.2.3", "http://[::1]"} {
		if _, _, _, err := FetchRemoteFileSafely(t.Context(), raw, 16); err == nil {
			t.Fatalf("accepted %s", raw)
		}
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/report":
			w.Header().Set("Content-Type", "text/html")
			_, _ = w.Write([]byte("%PDF-1.7 <div>"))
		case "/page":
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			_, _ = w.Write([]byte("<html><script>bad()</script><div>Hello</div><p>World</p></html>"))
		case "/ref":
			http.Redirect(w, r, "/report", http.StatusFound)
		case "/blocked":
			http.Redirect(w, r, "http://127.0.0.1/bad", http.StatusFound)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	old := assertURLSafe
	assertURLSafe = func(ctx context.Context, raw string) (string, string, error) {
		if strings.HasPrefix(raw, server.URL+"/") {
			return "127.0.0.1", "127.0.0.1", nil
		}
		return old(ctx, raw)
	}
	t.Cleanup(func() { assertURLSafe = old })
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	store := newMemoryAgentUploadStore()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(previous) })
	svc := NewAttachmentService()
	for _, suffix := range []string{"/blocked", "/missing"} {
		if _, err := svc.UploadFromURL(t.Context(), "actor", server.URL+suffix); err == nil || store.puts != 0 {
			t.Fatal("unsafe redirect or HTTP failure persisted")
		}
	}
	if _, _, _, err := FetchRemoteFileSafely(t.Context(), server.URL+"/report", 2); err == nil {
		t.Fatal("oversize body accepted")
	}
	pdf, err := svc.UploadFromURL(t.Context(), "actor", server.URL+"/ref")
	if err != nil || pdf.Name != "report.pdf" || pdf.MIMEType != "application/pdf" || !bytes.Equal(store.objects["actor-downloads/"+pdf.ID], []byte("%PDF-1.7 <div>")) {
		t.Fatal(pdf, err)
	}
	html, err := svc.UploadFromURL(t.Context(), "actor", server.URL+"/page")
	if err != nil || html.MIMEType != "text/html" {
		t.Fatal(html, err)
	}
	text := string(store.objects["actor-downloads/"+html.ID])
	if strings.Contains(text, "<") || strings.Contains(text, "bad") || !strings.Contains(text, "Hello") || !strings.Contains(text, "World") {
		t.Fatal(text)
	}
	before := len(store.objects)
	store.onPut = func(i int, key string) error {
		if i == 8 {
			return errors.New("lost receipt")
		}
		return nil
	}
	if _, err := svc.UploadInfos(t.Context(), "actor", agentUploadFileHeaders(t, "a", "b")); err == nil || len(store.objects) != before {
		t.Fatal("descriptor failure left partial data")
	}
}

type zeroReader struct{}

func (zeroReader) Read(p []byte) (int, error) { clear(p); return len(p), nil }

func TestReadUploadInfoDataRejectsOversizedInput(t *testing.T) {
	if _, err := readUploadInfoData(io.LimitReader(zeroReader{}, maxRemoteFileSize+1)); err == nil || !strings.Contains(err.Error(), "file size exceeds") {
		t.Fatal(err)
	}
}

func agentAttachmentPDF(text string) []byte {
	var pdf bytes.Buffer
	pdf.WriteString("%PDF-1.4\n")
	stream := "BT /F1 14 Tf 50 700 Td (" + text + ") Tj ET\n"
	objects := []string{
		"<< /Type /Catalog /Pages 2 0 R >>",
		"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
		"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
		"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
		fmt.Sprintf("<< /Length %d >>\nstream\n%sendstream", len(stream), stream),
	}
	var offsets []int
	for i, obj := range objects {
		offsets = append(offsets, pdf.Len())
		fmt.Fprintf(&pdf, "%d 0 obj\n%s\nendobj\n", i+1, obj)
	}
	xref := pdf.Len()
	fmt.Fprintf(&pdf, "xref\n0 %d\n0000000000 65535 f \n", len(objects)+1)
	for _, offset := range offsets {
		fmt.Fprintf(&pdf, "%010d 00000 n \n", offset)
	}
	fmt.Fprintf(&pdf, "trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n", len(objects)+1, xref)
	return pdf.Bytes()
}

func TestAgentAttachmentPDF(t *testing.T) {
	data := agentAttachmentPDF("Attachment")
	for _, method := range []string{"", "Plain Text", "plain_text", "PlainText"} {
		content, err := parseAgentUploadContent(t.Context(), "input.PDF", data, method)
		if err != nil || strings.TrimSpace(content) != "Attachment" {
			t.Fatal(method, content, err)
		}
	}
	if _, err := parseAgentUploadContent(t.Context(), "input.pdf", data, "remote@mineru"); !errors.Is(err, parser.ErrUnsupported) {
		t.Fatal(err)
	}
	for _, invalid := range [][]byte{nil, []byte("invalid"), agentAttachmentPDF("")} {
		if text, err := parseAgentUploadContent(t.Context(), "input.pdf", invalid, ""); err == nil || text != "" {
			t.Fatal("unreadable PDF accepted")
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := parseAgentUploadContent(ctx, "input.pdf", data, ""); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestAgentAttachmentOrderScratch(t *testing.T) {
	t.Setenv("MAX_FILE_NUM_PER_USER", "")
	f := scratch.New(t)
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { factory.SetStorage(old) })
	service := NewAttachmentService()
	data := agentAttachmentPDF("Attachment")
	var imageData bytes.Buffer
	if err := png.Encode(&imageData, image.NewGray(image.Rect(0, 0, 1, 1))); err != nil {
		t.Fatal(err)
	}
	files := agentUploadFileHeaders(t, "first", string(data), imageData.String())
	files[1].Filename = "report.pdf"
	files[2].Filename = "inline.png"
	rows, err := service.UploadInfos(t.Context(), f.Prefix, files)
	if err != nil || len(rows) != 3 {
		t.Fatal(err)
	}
	f.ReadObject(t, f.Prefix+"-downloads", rows[1].ID, data)
	var refs []map[string]any
	for _, row := range rows {
		refs = append(refs, map[string]any{"id": row.ID, "name": row.Name, "mime_type": row.MIMEType, "created_by": row.CreatedBy, "created_at": row.CreatedAt})
	}
	imageRef := refs[2]
	delete(imageRef, "created_at")
	for _, raw := range []bool{true, false} {
		texts, images, err := service.GetFileContents(t.Context(), f.Prefix, []map[string]any{refs[0], imageRef}, raw)
		expected := imageData.String()
		if !raw {
			expected = "data:image/png;base64," + base64.StdEncoding.EncodeToString(imageData.Bytes())
		}
		if err != nil || !reflect.DeepEqual(texts, []string{"first"}) || !reflect.DeepEqual(images, []string{expected}) {
			t.Fatal("text and image readback changed", err)
		}
	}
	imageRef["created_at"] = rows[2].CreatedAt
	items, err := service.ParseAgentUploads(t.Context(), f.Prefix, refs, "Plain Text")
	if err != nil || len(items) != 3 || !strings.Contains(items[0].(string), "first") || !strings.Contains(items[1].(string), "Attachment") || items[2] != "data:image/png;base64,"+base64.StdEncoding.EncodeToString(imageData.Bytes()) {
		t.Fatal(items, err)
	}
	if _, err := service.ParseAgentUploads(t.Context(), "other", refs, "Plain Text"); !errors.Is(err, ErrAgentFileUnavailable) {
		t.Fatal(err)
	}
	if contents, err := service.ParseAgentUploads(t.Context(), f.Prefix, refs, "untrusted"); !errors.Is(err, parser.ErrUnsupported) || contents != nil {
		t.Fatal(contents, err)
	}
	refs[1]["name"] = "plain.txt"
	if contents, err := service.ParseAgentUploads(t.Context(), f.Prefix, refs, "Plain Text"); !errors.Is(err, ErrAgentFileUnavailable) || contents != nil {
		t.Fatal(contents, err)
	}
	f.Journal.Event("agent-ordered-attachments-readback", map[string]any{"files": len(items), "tenant_checked": true})
}
