package handler

import (
	filesvc "multirag/internal/service/file"

	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
)

func TestFileLinkDefaultAddsWithoutReplacing(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	factory := storage.GetStorageFactory()
	original := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { dao.DB = previous; factory.SetStorage(original) })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.File{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	owner, root, id, a, b := f.Prefix+"o", f.Prefix+"r", f.Prefix+"f", f.Prefix+"a", f.Prefix+"b"
	active, location := "1", "source.txt"
	actor := &entity.User{ID: owner, Email: owner + "@example.test", Nickname: owner, Status: &active}
	for _, row := range []any{actor, &entity.Tenant{ID: owner, Status: &active}, &entity.File{ID: root, TenantID: owner, ParentID: root, CreatedBy: owner, Name: "/", Type: "folder"}, &entity.File{ID: id, ParentID: root, TenantID: owner, CreatedBy: owner, Name: location, Location: &location, Type: "doc", SourceType: "local", Size: 3}} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.Store.Put(t.Context(), root, location, []byte("xyz")); err != nil {
		t.Fatal(err)
	}
	handler := NewFileHandler(filesvc.NewFileService(), nil)
	router := gin.New()
	router.POST("/api/v1/files/link-to-datasets", func(c *gin.Context) { c.Set("user", actor) }, handler.LinkToDatasets)
	var initial string
	for _, kb := range []string{a, b} {
		if err := f.DB.Create(&entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Name: kb, ParserID: "naive", ParserConfig: entity.JSONMap{}, Permission: "team", Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		payload, err := json.Marshal(service.LinkToDatasetsRequest{FileIDs: []string{id, id}, KBIDs: []string{kb, kb}})
		if err != nil {
			t.Fatal(err)
		}
		resp := httptest.NewRecorder()
		router.ServeHTTP(resp, httptest.NewRequest(http.MethodPost, "/api/v1/files/link-to-datasets", bytes.NewReader(payload)))
		var result struct{ Data bool }
		if resp.Code != http.StatusOK || json.Unmarshal(resp.Body.Bytes(), &result) != nil || !result.Data {
			t.Fatalf("conversion: %s", resp.Body.String())
		}
		var doc string
		if err := f.Read.QueryRow("SELECT d.id FROM t_ai_documents d JOIN t_ai_file2documents m ON m.document_id=d.id WHERE m.file_id=$1 AND d.kb_id=$2", id, a).Scan(&doc); err != nil {
			t.Fatal(err)
		}
		if initial != "" && doc != initial {
			t.Fatal("first document replaced")
		}
		initial = doc
	}
	var links int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_file2documents WHERE file_id=$1", id).Scan(&links); err != nil || links != 2 {
		t.Fatalf("links %d: %v", links, err)
	}
}
