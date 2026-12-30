package file

import (
	"bytes"
	"context"
	"errors"
	"math"
	"mime/multipart"
	"reflect"
	"strings"
	"testing"
	"testing/iotest"

	"multirag/internal/dao"
	"multirag/internal/entity"
	serverconfig "multirag/internal/server/config"

	coresvc "multirag/internal/service"
	docsvc "multirag/internal/service/document"
	"multirag/internal/storage"
	"multirag/internal/testsupport/docindex"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/tokenizer"
)

func TestDeploymentUploadMaxBytes(t *testing.T) {
	for _, test := range []struct {
		primary, fallback string
		want              int64
	}{
		{"", "", 1 << 30}, {" \t", "105", 105}, {" 110 ", "2", 110},
		{"0", "2", 1 << 30}, {"-1", "2", 1 << 30}, {"2M", "12", 1 << 30},
		{"", "9223372036854775808", 1 << 30}, {"9223372036854775807", "", math.MaxInt64},
	} {
		t.Setenv("MAX_MULTIPART_CONTENT_LENGTH", test.primary)
		t.Setenv("MAX_CONTENT_LENGTH", test.fallback)
		if got := DeploymentUploadMaxBytes(); got != test.want {
			t.Fatalf("multipart %q global %q got %d, want %d", test.primary, test.fallback, got, test.want)
		}
	}
	for _, limit := range []int64{5, math.MaxInt64} {
		data, err := readDeploymentUploadData(strings.NewReader("hello"), limit)
		if err != nil || string(data) != "hello" {
			t.Fatal(data, err)
		}
	}
	if data, err := readDeploymentUploadData(strings.NewReader(""), 1); err != nil || len(data) != 0 {
		t.Fatal(data, err)
	}
	for _, limit := range []int64{0, -1, 4} {
		if data, err := readDeploymentUploadData(strings.NewReader("hello"), limit); err == nil || data != nil {
			t.Fatal("bad limit accepted", limit)
		}
	}
	if _, err := readDeploymentUploadData(iotest.ErrReader(context.Canceled), 12); !errors.Is(err, context.Canceled) {
		t.Fatal("read error not preserved", err)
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
		{"root", "root", coresvc.FileTypeFolder}, {"a", "root", coresvc.FileTypeFolder}, {"b", "a", coresvc.FileTypeFolder},
		{"c", "b", coresvc.FileTypeFolder}, {"sibling", "root", coresvc.FileTypeFolder}, {"text", "root", "txt"},
		{"loop1", "loop2", coresvc.FileTypeFolder}, {"loop2", "loop1", coresvc.FileTypeFolder},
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
		if ok, message := svc.MoveFiles(t.Context(), f.Prefix, test.src, test.dest, ""); ok || message != test.message || fingerprint() != original {
			t.Fatal(test, ok, message)
		}
	}
	if ok, message := svc.MoveFiles(t.Context(), f.Prefix, []string{"sibling"}, "b", ""); !ok {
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
		{ID: "root", ParentID: "root", TenantID: f.Prefix, Name: "/", Type: coresvc.FileTypeFolder},
		{ID: "other", ParentID: "root", TenantID: "other", Name: "shared", Type: coresvc.FileTypeFolder},
		{ID: "a", ParentID: "root", TenantID: f.Prefix, Name: "note.txt", Type: "txt"},
		{ID: "b", ParentID: "root", TenantID: "other", Name: "note_1.txt", Type: "txt"},
	} {
		if err := f.DB.Create(&file).Error; err != nil {
			t.Fatal(err)
		}
	}
	s := NewFileService()
	if got, err := s.getUniqueFilename(t.Context(), "note.txt", "root", f.Prefix); err != nil || got != "note_1.txt" {
		t.Fatal(got)
	}
	if _, err := s.CreateFolder(t.Context(), f.Prefix, "shared", "root", coresvc.FileTypeFolder); err != nil {
		t.Fatal(err)
	}
	if _, err := s.CreateFolder(t.Context(), f.Prefix, "shared", "root", coresvc.FileTypeFolder); err == nil {
		t.Fatal("same-tenant collision accepted")
	}
	if _, err := s.CreateFolder(t.Context(), f.Prefix, "invalid", "other", coresvc.FileTypeFolder); err == nil {
		t.Fatal("foreign parent accepted")
	}
	var id string
	if err := f.Read.QueryRow("SELECT id FROM t_ai_files WHERE tenant_id=$1 AND parent_id='root' AND name='shared'", f.Prefix).Scan(&id); err != nil {
		t.Fatal(err)
	}
	if ids, err := s.fileDAO.GetIDListByID(t.Context(), dao.DB, "root", f.Prefix, []string{"", "shared"}, 1, []string{"root"}); err != nil || !reflect.DeepEqual(ids, []string{"root", id}) {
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
		&entity.File{ID: source, ParentID: source, TenantID: f.Prefix, CreatedBy: f.Prefix, Name: "source", Type: coresvc.FileTypeFolder},
		&entity.File{ID: destination, ParentID: source, TenantID: f.Prefix, CreatedBy: f.Prefix, Name: "target", Type: coresvc.FileTypeFolder},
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
	if err := f.Store.Put(t.Context(), source, name, []byte("payload")); err != nil {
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
	if ok, _ := svc.MoveFiles(t.Context(), f.Prefix, []string{leaf}, destination, "renamed.txt"); ok {
		t.Fatal("foreign link accepted")
	}
	check(name, source, name)
	if err := f.DB.Model(&entity.Document{}).Where("id=?", second).Update("kb_id", "kb").Error; err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Exec("ALTER TABLE t_ai_documents ADD CONSTRAINT reject_second CHECK(id<>'second' OR name<>'rejected.txt')").Error; err != nil {
		t.Fatal(err)
	}
	if ok, msg := svc.MoveFiles(t.Context(), f.Prefix, []string{leaf}, destination, "rejected.txt"); ok || msg != "Database error (Document rename)!" {
		t.Fatal(ok, msg)
	}
	check(name, source, name)
	// Lose the acknowledgement on the second index write, after both rows were changed.
	if tokenizer.GetPoolStats()["initialized"] != true {
		t.Chdir("../../..")
		if err := tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 2}); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(tokenizer.Close)
	}
	index := &renameIndex{Index: &docindex.Index{Datasets: map[string]bool{"kb": true}, Rows: map[string]map[string]any{
		first: {"doc_id": first, "kb_id": "kb", "docnm_kwd": name}, second: {"doc_id": second, "kb_id": "kb", "docnm_kwd": name},
	}}}
	service := docsvc.NewDocumentService(index)
	if err := renameFile(t.Context(), &entity.File{ID: leaf, TenantID: f.Prefix}, &entity.File{ID: destination}, "lost.txt", service); err == nil {
		t.Fatal("lost acknowledgement accepted")
	}
	check(name, source, name)
	if index.writes != 4 || index.Rows[first]["docnm_kwd"] != name || index.Rows[second]["docnm_kwd"] != name {
		t.Fatal("title rollback failed", index.writes, index.Rows)
	}
	if ok, msg := svc.MoveFiles(t.Context(), f.Prefix, []string{leaf}, "", "renamed.txt"); !ok {
		t.Fatal(msg)
	}
	check("renamed.txt", source, name)
	if ok, msg := svc.MoveFiles(t.Context(), f.Prefix, []string{leaf}, destination, "moved.txt"); !ok {
		t.Fatal(msg)
	}
	check("moved.txt", destination, "moved.txt")
	if f.Store.ObjExist(t.Context(), source, name) {
		t.Fatal("unexpected old object")
	}
}

type renameIndex struct {
	*docindex.Index
	writes int
}

func (*renameIndex) Type() string { return string(serverconfig.EngineElasticsearch) }

func (index *renameIndex) UpdateChunks(ctx context.Context, condition, values map[string]any, base, kb string) error {
	if err := index.Index.UpdateChunks(ctx, condition, values, base, kb); err != nil {
		return err
	}
	index.writes++
	if index.writes == 2 {
		return errors.New("controlled lost title acknowledgement")
	}
	return nil
}

type cancelAfterStorage struct {
	storage.Storage
	cancel context.CancelFunc
}

func (s cancelAfterStorage) Put(ctx context.Context, bucket, key string, data []byte, tenant ...string) error {
	err := s.Storage.Put(ctx, bucket, key, data, tenant...)
	if err == nil {
		s.cancel()
	}
	return err
}

func (s cancelAfterStorage) Move(ctx context.Context, from, key, to, name string) bool {
	ok := s.Storage.Move(ctx, from, key, to, name)
	if ok {
		s.cancel()
	}
	return ok
}

func TestFileCancelAfterStorageWrite(t *testing.T) {
	f := scratch.New(t)
	factory := storage.GetStorageFactory()
	beforeDB, old := dao.DB, factory.GetStorage()
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = beforeDB; factory.SetStorage(old) })
	if err := f.DB.AutoMigrate(&entity.File{}, &entity.File2Document{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	src, dst := f.Prefix+"source", f.Prefix+"target"
	for _, id := range []string{src, dst} {
		if err := f.DB.Create(&entity.File{ID: id, ParentID: src, TenantID: f.Prefix, CreatedBy: f.Prefix, Name: id, Type: coresvc.FileTypeFolder}).Error; err != nil {
			t.Fatal(err)
		}
	}
	const name = "cancel.txt"
	var body bytes.Buffer
	writer := multipart.NewWriter(&body)
	part, err := writer.CreateFormFile("file", name)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := part.Write([]byte("content")); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	form, err := multipart.NewReader(&body, writer.Boundary()).ReadForm(1024)
	if err != nil {
		t.Fatal(err)
	}
	defer form.RemoveAll()
	svc := NewFileService()
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	factory.SetStorage(f.Store)
	header := form.File["file"][0]
	for _, size := range []int64{-1, 1, 8, math.MaxInt64} {
		second := *header
		second.Filename, second.Size = "unexpected/other.txt", size
		if _, err := svc.UploadFile(ctx, f.Prefix, src, []*multipart.FileHeader{header, &second}, 14); err == nil {
			t.Fatalf("invalid second header %d accepted", size)
		}
	}
	if _, err := svc.UploadFile(ctx, f.Prefix, src, []*multipart.FileHeader{header, header}, 13); err == nil {
		t.Fatal("aggregate excess accepted")
	}
	var changed int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_files WHERE id NOT IN ($1, $2)", src, dst).Scan(&changed); err != nil || changed != 0 || len(f.ObjectKeys(t)) != 0 {
		t.Fatal("upload preflight changed SQL or objects", changed, err)
	}
	factory.SetStorage(cancelAfterStorage{Storage: f.Store, cancel: cancel})
	if rows, err := svc.UploadFile(ctx, f.Prefix, src, form.File["file"], DeploymentUploadMaxBytes()); err != nil || len(rows) != 1 || ctx.Err() == nil {
		t.Fatalf("upload during cancellation: rows=%d error=%v canceled=%v", len(rows), err, ctx.Err())
	}
	verify := func(parent string) string {
		t.Helper()
		var id string
		if err := f.Read.QueryRow("SELECT id FROM t_ai_files WHERE tenant_id=$1 AND parent_id=$2 AND name=$3 AND location=$3", f.Prefix, parent, name).Scan(&id); err != nil || id == "" {
			t.Fatal("file metadata missing after storage write", err)
		}
		f.ReadObject(t, parent, name, []byte("content"))
		return id
	}
	id := verify(src)
	moveCtx, stop := context.WithCancel(t.Context())
	defer stop()
	factory.SetStorage(cancelAfterStorage{Storage: f.Store, cancel: stop})
	if ok, msg := svc.MoveFiles(moveCtx, f.Prefix, []string{id}, dst, ""); !ok || moveCtx.Err() == nil {
		t.Fatalf("move during cancellation: %s canceled=%v", msg, moveCtx.Err())
	}
	if verify(dst) != id || f.Store.ObjExist(t.Context(), src, name) {
		t.Fatal("move left stale metadata or source object")
	}
}
