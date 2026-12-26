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

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/parser/parser"
	"multirag/internal/server"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/tokenizer"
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

func TestMoveFilesRejectsInvalidTargetBeforeAnyWrite(t *testing.T) {
	f := scratch.New(t)
	beforeDB := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = beforeDB })
	if err := f.DB.AutoMigrate(&entity.File{}); err != nil {
		t.Fatal(err)
	}
	for _, row := range []struct{ id, parent, kind string }{
		{"root", "root", FileTypeFolder}, {"a", "root", FileTypeFolder}, {"b", "a", FileTypeFolder},
		{"c", "b", FileTypeFolder}, {"sibling", "root", FileTypeFolder}, {"text", "root", "txt"},
		{"loop1", "loop2", FileTypeFolder}, {"loop2", "loop1", FileTypeFolder},
	} {
		if err := f.DB.Create(&entity.File{ID: row.id, ParentID: row.parent, TenantID: f.Prefix, CreatedBy: f.Prefix, Name: row.id, Type: row.kind}).Error; err != nil {
			t.Fatal(err)
		}
	}
	fingerprint := func() string {
		t.Helper()
		var data string
		if err := f.Read.QueryRow("SELECT jsonb_agg(to_jsonb(f) ORDER BY id)::text FROM t_ai_files f").Scan(&data); err != nil {
			t.Fatal(err)
		}
		return data
	}
	original := fingerprint()
	svc := NewFileService()
	for _, test := range []struct {
		src           []string
		dest, message string
	}{
		{[]string{"a"}, "a", "Cannot move a folder to itself."},
		{[]string{"sibling", "a"}, "c", "Cannot move a folder into its own subfolder."},
		{[]string{"a"}, "text", "Destination is not a folder."},
		{[]string{"a"}, "loop1", "Parent folder not found!"},
	} {
		if ok, message := svc.MoveFiles(f.Prefix, test.src, test.dest, ""); ok || message != test.message || fingerprint() != original {
			t.Fatal(test, ok, message)
		}
	}
	if ok, message := svc.MoveFiles(f.Prefix, []string{"sibling"}, "b", ""); !ok {
		t.Fatal(message)
	}
	var count int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_files WHERE name='sibling' AND parent_id='b'").Scan(&count); err != nil || count != 1 {
		t.Fatal(count, err)
	}
}

func TestFileNamesAreTenantScoped(t *testing.T) {
	f := scratch.New(t)
	beforeDB := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = beforeDB })
	if err := f.DB.AutoMigrate(&entity.File{}); err != nil {
		t.Fatal(err)
	}
	for _, file := range []entity.File{
		{ID: "root", ParentID: "root", TenantID: f.Prefix, Name: "/", Type: FileTypeFolder},
		{ID: "other", ParentID: "root", TenantID: "other", Name: "shared", Type: FileTypeFolder},
		{ID: "a", ParentID: "root", TenantID: f.Prefix, Name: "note.txt", Type: "txt"},
		{ID: "b", ParentID: "root", TenantID: "other", Name: "note_1.txt", Type: "txt"},
	} {
		if err := f.DB.Create(&file).Error; err != nil {
			t.Fatal(err)
		}
	}
	s := NewFileService()
	if got := s.getUniqueFilename("note.txt", "root", f.Prefix); got != "note_1.txt" {
		t.Fatal(got)
	}
	if _, err := s.CreateFolder(f.Prefix, "shared", "root", FileTypeFolder); err != nil {
		t.Fatal(err)
	}
	if _, err := s.CreateFolder(f.Prefix, "shared", "root", FileTypeFolder); err == nil {
		t.Fatal("same-tenant collision accepted")
	}
	if _, err := s.CreateFolder(f.Prefix, "invalid", "other", FileTypeFolder); err == nil {
		t.Fatal("foreign parent accepted")
	}
	var id string
	if err := f.Read.QueryRow("SELECT id FROM t_ai_files WHERE tenant_id=$1 AND parent_id='root' AND name='shared'", f.Prefix).Scan(&id); err != nil {
		t.Fatal(err)
	}
	if ids, err := s.fileDAO.GetIDListByID("root", f.Prefix, []string{"", "shared"}, 1, []string{"root"}); err != nil || !reflect.DeepEqual(ids, []string{"root", id}) {
		t.Fatal(ids, err)
	}
}

func TestMoveFilesRenamesAllLinkedDocuments(t *testing.T) {
	f := scratch.New(t)
	beforeDB := dao.DB
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	dao.DB = f.DB
	factory.SetStorage(f.Store)
	t.Cleanup(func() { dao.DB = beforeDB; factory.SetStorage(old) })
	if err := f.DB.AutoMigrate(&entity.File{}, &entity.File2Document{}, &entity.Document{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	leaf, first, second, name := "leaf", "first", "second", "before.txt"
	source, destination := f.Prefix+"source", f.Prefix+"target"
	for _, row := range []any{
		&entity.File{ID: source, ParentID: source, TenantID: f.Prefix, CreatedBy: f.Prefix, Name: "source", Type: FileTypeFolder},
		&entity.File{ID: destination, ParentID: source, TenantID: f.Prefix, CreatedBy: f.Prefix, Name: "target", Type: FileTypeFolder},
		&entity.File{ID: leaf, ParentID: source, TenantID: f.Prefix, CreatedBy: f.Prefix, Name: name, Type: "doc", Location: &name},
		&entity.Knowledgebase{ID: "kb", Name: "fixture", TenantID: f.Prefix, CreatedBy: f.Prefix},
		&entity.Knowledgebase{ID: "foreign", Name: "foreign", TenantID: "other", CreatedBy: "other"},
		&entity.Document{ID: first, KbID: "kb", Name: &name, ParserID: "naive", ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: second, KbID: "foreign", Name: &name, ParserID: "naive", ParserConfig: entity.JSONMap{}},
		&entity.File2Document{ID: "a", FileID: &leaf, DocumentID: &first},
		&entity.File2Document{ID: "b", FileID: &leaf, DocumentID: &first},
		&entity.File2Document{ID: "c", FileID: &leaf, DocumentID: &second},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.Store.Put(source, name, []byte("payload")); err != nil {
		t.Fatal(err)
	}
	check := func(title, parent, key string) {
		t.Helper()
		var count int
		if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_files WHERE id=$1 AND name=$2 AND parent_id=$3 AND location=$4", leaf, title, parent, key).Scan(&count); err != nil || count != 1 {
			t.Fatal("wrong source file", err, count)
		}
		if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_documents WHERE name=$1", title).Scan(&count); err != nil || count != 2 {
			t.Fatal("partial rename", err, count)
		}
		f.ReadObject(t, parent, key, []byte("payload"))
	}
	svc := NewFileService()
	if ok, _ := svc.MoveFiles(f.Prefix, []string{leaf}, destination, "renamed.txt"); ok {
		t.Fatal("foreign link accepted")
	}
	check(name, source, name)
	if err := f.DB.Model(&entity.Document{}).Where("id=?", second).Update("kb_id", "kb").Error; err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Exec("ALTER TABLE t_ai_documents ADD CONSTRAINT reject_second CHECK(id<>'second' OR name<>'rejected.txt')").Error; err != nil {
		t.Fatal(err)
	}
	if ok, msg := svc.MoveFiles(f.Prefix, []string{leaf}, destination, "rejected.txt"); ok || msg != "Database error (Document rename)!" {
		t.Fatal(ok, msg)
	}
	check(name, source, name)
	// Lose the acknowledgement on the second index write, after both rows were changed.
	if tokenizer.GetPoolStats()["initialized"] != true {
		t.Chdir("../..")
		if err := tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 2}); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(tokenizer.Close)
	}
	index := &renameIndex{deleteLiveIndex: &deleteLiveIndex{datasets: map[string]bool{"kb": true}, rows: map[string]map[string]any{
		first: {"doc_id": first, "kb_id": "kb", "docnm_kwd": name}, second: {"doc_id": second, "kb_id": "kb", "docnm_kwd": name},
	}}}
	service := NewDocumentService(index)
	service.engineType = server.EngineElasticsearch
	if err := renameFile(&entity.File{ID: leaf, TenantID: f.Prefix}, &entity.File{ID: destination}, "lost.txt", service); err == nil {
		t.Fatal("lost acknowledgement accepted")
	}
	check(name, source, name)
	if index.writes != 4 || index.rows[first]["docnm_kwd"] != name || index.rows[second]["docnm_kwd"] != name {
		t.Fatal("title rollback failed", index.writes, index.rows)
	}
	if ok, msg := svc.MoveFiles(f.Prefix, []string{leaf}, "", "renamed.txt"); !ok {
		t.Fatal(msg)
	}
	check("renamed.txt", source, name)
	if ok, msg := svc.MoveFiles(f.Prefix, []string{leaf}, destination, "moved.txt"); !ok {
		t.Fatal(msg)
	}
	check("moved.txt", destination, "moved.txt")
	if f.Store.ObjExist(source, name) {
		t.Fatal("unexpected old object")
	}
}

type renameIndex struct {
	*deleteLiveIndex
	writes int
}

func (index *renameIndex) UpdateChunks(ctx context.Context, condition, values map[string]any, base, kb string) error {
	if err := index.deleteLiveIndex.UpdateChunks(ctx, condition, values, base, kb); err != nil {
		return err
	}
	index.writes++
	if index.writes == 2 {
		return errors.New("controlled lost title acknowledgement")
	}
	return nil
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
	service := NewFileService()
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
