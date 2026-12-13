package service

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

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
	service := NewFileService()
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
		if _, _, _, err := fetchRemoteFileSafely(t.Context(), raw, 16); err == nil {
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
	svc := NewFileService()
	for _, suffix := range []string{"/blocked", "/missing"} {
		if _, err := svc.UploadFromURL(t.Context(), "actor", server.URL+suffix); err == nil || store.puts != 0 {
			t.Fatal("unsafe redirect or HTTP failure persisted")
		}
	}
	if _, _, _, err := fetchRemoteFileSafely(t.Context(), server.URL+"/report", 2); err == nil {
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
