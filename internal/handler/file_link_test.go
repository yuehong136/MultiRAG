package handler

import (
	filesvc "multirag/internal/service/file"

	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/service"
	docsvc "multirag/internal/service/document"
	"multirag/internal/storage"
	"multirag/internal/testsupport/docindex"
	"multirag/internal/testsupport/scratch"
)

func TestFileLinkAddAndDefaultReplace(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	factory := storage.GetStorageFactory()
	original := factory.GetStorage()
	factory.SetStorage(f.Store)
	t.Cleanup(func() { dao.DB = previous; factory.SetStorage(original) })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.File{}, &entity.File2Document{}, &entity.UserTenant{}, &entity.Task{}); err != nil {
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
	index := &docindex.Index{Datasets: map[string]bool{}}
	handler.file2DocumentService.SetDocumentRetirer(docsvc.NewDocumentDeleteService(f.DB, f.Redis, index, f.Store, serverconfig.EngineElasticsearch))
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
		router.ServeHTTP(resp, httptest.NewRequest(http.MethodPost, "/api/v1/files/link-to-datasets?mode=add", bytes.NewReader(payload)))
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
	request := func(query, body string, want common.ErrorCode) {
		t.Helper()
		resp := httptest.NewRecorder()
		router.ServeHTTP(resp, httptest.NewRequest(http.MethodPost, "/api/v1/files/link-to-datasets"+query, strings.NewReader(body)))
		var result struct {
			Code *common.ErrorCode
			Data bool
		}
		if resp.Code != http.StatusOK || json.Unmarshal(resp.Body.Bytes(), &result) != nil || result.Code == nil || *result.Code != want || result.Data != (want == common.CodeSuccess) {
			t.Fatalf("query %s body %s: %s", query, body, resp.Body.String())
		}
	}
	read := func(want int) {
		t.Helper()
		if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_file2documents WHERE file_id=$1", id).Scan(&links); err != nil || links != want {
			t.Fatalf("links %d, expected %d: %v", links, want, err)
		}
		f.ReadObject(t, root, location, []byte("xyz"))
	}
	body := func(fields string) string {
		return fmt.Sprintf(`{"file_ids":[%q],%s}`, id, fields)
	}
	for _, invalid := range []string{
		`{}`, `{"kb_ids":[]}`, `{"file_ids":[],"kb_ids":[]}`, `{"file_ids":[null],"kb_ids":[]}`,
		fmt.Sprintf(`{"file_ids":[%q]}`, id), body(`"kb_ids":null`), body(`"kb_ids":[],"remove_kb_ids":null`),
		body(`"kb_ids":[" "]`), body(`"kb_ids":[false]`), body(`"KB_IDS":[]`), body(`"kb_ids":[],"extra":true`),
		body(`"kb_ids":["a"],"kb_ids":[]`), body(`"kb_ids":["a"],"remove_kb_ids":["a"]`),
		body(`"kb_ids":[],"remove_kb_ids":[""]`), body(`"kb_ids":[]`) + "{}",
	} {
		request("", invalid, common.CodeArgumentError)
	}
	for _, query := range []string{"?mode=", "?mode=add&mode=replace", "?mode=other", "?bad=1"} {
		request(query, body(`"kb_ids":[]`), common.CodeArgumentError)
	}
	remove := body(fmt.Sprintf(`"kb_ids":[],"remove_kb_ids":[%q]`, a))
	request("?mode=add", remove, common.CodeArgumentError)
	request("", body(`"kb_ids":[],"remove_kb_ids":["unavailable"]`), common.CodeDataError)
	read(2)
	request("", body(`"kb_ids":[],"remove_kb_ids":[]`), common.CodeSuccess)
	read(2)
	request("?mode=replace", remove, common.CodeSuccess)
	read(1)
	request("", remove, common.CodeSuccess)
	read(1)
	request("", body(fmt.Sprintf(`"kb_ids":[%q]`, a)), common.CodeSuccess)
	read(1)
	var current string
	if err := f.Read.QueryRow("SELECT kb_id FROM t_ai_documents").Scan(&current); err != nil || current != a {
		t.Fatal("omitted mode did not replace", current, err)
	}
	request("", body(`"kb_ids":[]`), common.CodeSuccess)
	read(0)
}
