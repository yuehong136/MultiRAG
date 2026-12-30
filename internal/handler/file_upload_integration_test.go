//go:build integration

package handler

import (
	"bytes"
	"encoding/json"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	filesvc "multirag/internal/service/file"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
)

func TestFileDeploymentUpload(t *testing.T) {
	f := scratch.New(t)
	factory := storage.GetStorageFactory()
	oldDB, oldStorage := dao.DB, factory.GetStorage()
	dao.DB = f.DB
	factory.SetStorage(f.Store)
	t.Cleanup(func() { dao.DB = oldDB; factory.SetStorage(oldStorage) })
	if err := f.DB.AutoMigrate(&entity.File{}, &entity.Document{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	owner, root := f.Prefix+"owner", f.Prefix+"folder"
	if err := f.DB.Create(&entity.File{ID: root, ParentID: root, TenantID: owner, CreatedBy: owner, Name: "/", Type: "folder"}).Error; err != nil {
		t.Fatal(err)
	}
	router := gin.New()
	handler := NewFileHandler(filesvc.NewFileService(), nil)
	router.POST("/api/v1/files", func(c *gin.Context) { c.Set("user", &entity.User{ID: owner}) }, handler.UploadFile)

	data := bytes.Repeat([]byte("x"), (10<<20)+7)
	var body bytes.Buffer
	form := multipart.NewWriter(&body)
	if err := form.WriteField("parent_id", root); err != nil {
		t.Fatal(err)
	}
	part, err := form.CreateFormFile("file", "large.txt")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = part.Write(data); err != nil {
		t.Fatal(err)
	}
	if err = form.Close(); err != nil {
		t.Fatal(err)
	}
	post := func(payload io.Reader, length int64, status int) {
		t.Helper()
		req := httptest.NewRequest(http.MethodPost, "/api/v1/files", payload)
		req.Header.Set("Content-Type", form.FormDataContentType())
		req.ContentLength = length
		resp := httptest.NewRecorder()
		router.ServeHTTP(resp, req)
		var result struct{ Code *common.ErrorCode }
		if resp.Code != status || json.Unmarshal(resp.Body.Bytes(), &result) != nil || result.Code == nil || (*result.Code == common.CodeSuccess) != (status == http.StatusOK) {
			t.Fatalf("upload %d: %d %s", length, resp.Code, resp.Body.String())
		}
	}
	size := int64(body.Len())
	t.Setenv(common.EnvMaxContentLength, "1")
	t.Setenv(common.EnvMaxMultipartContentLength, strconv.FormatInt(size-1, 10))
	declared := bytes.NewReader(body.Bytes())
	post(declared, size, http.StatusRequestEntityTooLarge)
	if declared.Len() != body.Len() {
		t.Fatal("read body with oversized declared length")
	}
	for _, length := range []int64{-1, 1} {
		post(bytes.NewReader(body.Bytes()), length, http.StatusRequestEntityTooLarge)
	}
	t.Setenv(common.EnvMaxMultipartContentLength, strconv.FormatInt(size, 10))
	post(io.MultiReader(bytes.NewReader(body.Bytes()), strings.NewReader("!")), -1, http.StatusRequestEntityTooLarge)
	var rows int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_files").Scan(&rows); err != nil || rows != 1 || len(f.ObjectKeys(t)) != 0 {
		t.Fatal("oversize caused mutation", rows, err)
	}
	post(bytes.NewReader(body.Bytes()), size, http.StatusOK)
	var stored int64
	if err := f.Read.QueryRow("SELECT size FROM t_ai_files WHERE parent_id=$1 AND name='large.txt'", root).Scan(&stored); err != nil || stored != int64(len(data)) {
		t.Fatal(stored, err)
	}
	f.ReadObject(t, root, "large.txt", data)
}
