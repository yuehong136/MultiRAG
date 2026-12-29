package file

import (
	"testing"

	"multirag/internal/dao"
	"multirag/internal/entity"
	serverconfig "multirag/internal/server/config"

	docsvc "multirag/internal/service/document"
	"multirag/internal/storage"
	"multirag/internal/testsupport/docindex"
	"multirag/internal/testsupport/scratch"
)

func TestFileDeleteRetiresLinkedDocuments(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	factory := storage.GetStorageFactory()
	original := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { dao.DB = previous; factory.SetStorage(original) })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.File{}, &entity.File2Document{}, &entity.Task{}); err != nil {
		t.Fatal(err)
	}
	owner, root, fileID, kb, doc, task := f.Prefix+"o", f.Prefix+"r", f.Prefix+"f", f.Prefix+"kb", f.Prefix+"doc", f.Prefix+"task"
	active, location := "1", "source.txt"
	for _, row := range []any{
		&entity.User{ID: owner, Email: owner + "@example.test", Nickname: owner, Status: &active},
		&entity.Tenant{ID: owner, Status: &active},
		&entity.File{ID: root, TenantID: owner, ParentID: root, CreatedBy: owner, Name: "/", Type: "folder"},
		&entity.File{ID: fileID, ParentID: root, TenantID: owner, CreatedBy: owner, Name: location, Location: &location, Type: "doc", SourceType: "local", Size: 3},
		&entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Name: kb, ParserID: "naive", ParserConfig: entity.JSONMap{}, Permission: "team", Status: &active, DocNum: 1, TokenNum: 30, ChunkNum: 10},
		&entity.Document{ID: doc, KbID: kb, CreatedBy: owner, Name: &location, Type: "doc", ParserID: "naive", ParserConfig: entity.JSONMap{}, Suffix: "txt", Location: &location, Status: &active, Size: 3, TokenNum: 30, ChunkNum: 10},
		&entity.File2Document{ID: f.Prefix + "link", FileID: &fileID, DocumentID: &doc},
		&entity.Task{ID: task, DocID: doc, Progress: 0.2},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.Store.Put(t.Context(), root, location, []byte("xyz")); err != nil {
		t.Fatal(err)
	}
	index := &docindex.Index{Datasets: map[string]bool{kb: true}, Rows: map[string]map[string]any{}, Metadata: map[string]string{}, ExpectedBase: map[string]string{kb: "multirag_" + owner}, FailDelete: true}
	svc := NewFileService()
	svc.documentService = docsvc.NewDocumentDeleteService(f.DB, f.Redis, index, f.Store, serverconfig.EngineElasticsearch)
	check := func(want int) {
		t.Helper()
		var files, links, docs, tasks, count, tokens, chunks int
		err := f.Read.QueryRow("SELECT (SELECT count(*) FROM t_ai_files WHERE id=$1),(SELECT count(*) FROM t_ai_file2documents WHERE file_id=$1),(SELECT count(*) FROM t_ai_documents WHERE id=$2),(SELECT count(*) FROM t_ai_tasks WHERE doc_id=$2),doc_num,token_num,chunk_num FROM t_ai_knowledgebases WHERE id=$3", fileID, doc, kb).Scan(&files, &links, &docs, &tasks, &count, &tokens, &chunks)
		if err != nil || files != want || links != want || docs != want || tasks != want || count != want || tokens != 30*want || chunks != 10*want {
			t.Fatalf("unexpected readback %d %d %d %d %d %d %d: %v", files, links, docs, tasks, count, tokens, chunks, err)
		}
	}
	if ok, _ := svc.DeleteFiles(t.Context(), owner, []string{fileID}); ok {
		t.Fatal("index failure reported as success")
	}
	check(1)
	f.ReadObject(t, root, location, []byte("xyz"))
	index.FailDelete = false
	if ok, msg := svc.DeleteFiles(t.Context(), owner, []string{fileID}); !ok {
		t.Fatal(msg)
	}
	check(0)
	if exists, err := f.Store.ObjectExists(t.Context(), root, location); err != nil || exists {
		t.Fatalf("source removal: %v %v", exists, err)
	}
}
