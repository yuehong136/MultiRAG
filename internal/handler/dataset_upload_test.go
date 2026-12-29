package handler

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/service"
	"multirag/internal/testsupport/scratch"
	"multirag/tests/support"
)

type importSink struct {
	engine.DocEngine
	mu       sync.Mutex
	writes   []string
	metadata string
}

func (s *importSink) record(value string) ([]string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.writes = append(s.writes, value)
	return []string{}, nil
}

func (s *importSink) InsertChunks(_ context.Context, rows []map[string]any, index, kb string) ([]string, error) {
	return s.record(fmt.Sprint(index, "/", kb, "/", rows[0]["id"]))
}
func (s *importSink) MetadataStoreExists(_ context.Context, tenant string) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.metadata == tenant, nil
}
func (s *importSink) CreateMetadataStore(_ context.Context, tenant string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.writes = append(s.writes, "create/"+tenant)
	s.metadata = tenant
	return nil
}
func (s *importSink) InsertMetadata(_ context.Context, rows []map[string]any, tenant string) ([]string, error) {
	return s.record(fmt.Sprint(tenant, "/", rows[0]["id"]))
}

func TestUploadDatasetFile(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, row := range []any{
		&entity.Tenant{ID: "owner", Status: &active},
		&entity.UserTenant{ID: "owner", UserID: "owner", TenantID: "owner", Role: "owner", Status: &active},
		&entity.UserTenant{ID: "reader", UserID: "reader", TenantID: "owner", Role: "normal", Status: &active},
		&entity.Knowledgebase{ID: "dataset", TenantID: "owner", CreatedBy: "owner", Name: "docs", Permission: "team", ParserID: "naive", ParserConfig: entity.JSONMap{}, Status: &active},
		&entity.Document{ID: "document", KbID: "dataset", CreatedBy: "owner", ParserID: "naive", ParserConfig: entity.JSONMap{}, Status: &active},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	sink := new(importSink)
	app := gin.New()
	app.Use(func(c *gin.Context) {
		if user, ok := strings.CutPrefix(c.GetHeader("Authorization"), "Bearer "); ok {
			c.Set("user", &entity.User{ID: user})
		}
	})
	const prefix = "/api/v1/tenant/dev_insert_"
	app.POST(prefix+"chunks_from_file", NewChunkStoreHandler(service.NewChunkStoreService(sink)).InsertChunksFromFile)
	app.POST(prefix+"metadata_from_file", NewTenantHandler(service.NewTenantService(sink), nil).InsertMetadataFromFile)
	request := func(kind, user, body string) int {
		req := httptest.NewRequest("POST", prefix+kind+"_from_file", strings.NewReader(body))
		if user != "" {
			req.Header.Set("Authorization", "Bearer "+user)
		}
		recorder := httptest.NewRecorder()
		app.ServeHTTP(recorder, req)
		var envelope struct {
			Code *int `json:"code"`
		}
		if json.Unmarshal(recorder.Body.Bytes(), &envelope) != nil || envelope.Code == nil {
			t.Fatal(recorder.Body.String())
		}
		return *envelope.Code
	}
	dir := t.TempDir()
	binary := os.Getenv("MULTIRAG_IMPORT_CLI")
	var server *httptest.Server
	if binary != "" {
		server = support.RegisteredHTTPServer(t, app)
		t.Cleanup(server.Close)
	}
	for _, kind := range []string{"chunks", "metadata"} {
		body := `{"chunks":[{"kb_id":"dataset","id":"document","meta_fields":{"k":"v"}}]}`
		if kind == "chunks" {
			body = `{"knowledgebase_id":"dataset","chunks":[{"kb_id":"dataset","doc_id":"document","id":"chunk"}]}`
		}
		for _, user := range []string{"", "foreign", "reader"} {
			if code := request(kind, user, body); code == 0 {
				t.Fatal("unauthorized upload", kind, user)
			}
		}
		for _, bad := range []string{`{"file_path":"ignored"}`, body + "{}", `{"chunks":[]}`, strings.TrimSuffix(body, "]}") + `,{"id":"missing","kb_id":"dataset","doc_id":"missing"}]}`} {
			if request(kind, "owner", bad) == 0 {
				t.Fatal("accepted invalid upload", bad)
			}
		}
		if kind == "metadata" {
			for _, invalid := range []string{
				`{"chunks":[{"kb_id":"dataset","id":"document","meta_fields":[]}]}`,
				`{"chunks":[{"kb_id":"dataset","id":"document","meta_fields":{"key":1}},{"kb_id":"dataset","id":"foreign","meta_fields":{"key":2}}]}`,
			} {
				if code := request(kind, "owner", invalid); code == 0 {
					t.Fatal("invalid metadata batch accepted")
				}
			}
			if exists, _ := sink.MetadataStoreExists(t.Context(), "owner"); exists {
				t.Fatal("created metadata storage for invalid request")
			}
		}
		if binary == "" {
			if code := request(kind, "owner", body); code != 0 {
				t.Fatal(code)
			}
			continue
		}
		file := filepath.Join(dir, kind+".json")
		if err := os.WriteFile(file, []byte(body), 0600); err != nil {
			t.Fatal(err)
		}
		invoke := func(path string) error {
			cmd := exec.CommandContext(t.Context(), binary, "--host", strings.TrimPrefix(server.URL, "http://"), "--token", "owner", fmt.Sprintf("INSERT %s FROM FILE '%s';", kind, path))
			cmd.Dir = dir
			output, err := cmd.CombinedOutput()
			if strings.Contains(string(output), dir) {
				t.Fatal("path exposed")
			}
			return err
		}
		if err := invoke(file); err != nil {
			t.Fatal(kind, err)
		}
		if err := os.Truncate(file, common.MaxDatasetImportBytes+1); err != nil {
			t.Fatal(err)
		}
		if invoke(file) == nil || invoke(dir) == nil {
			t.Fatal("nonregular/oversized input accepted")
		}
	}
	sink.mu.Lock()
	defer sink.mu.Unlock()
	if got := strings.Join(sink.writes, ","); got != "multirag_owner/dataset/chunk,create/owner,owner/document" {
		t.Fatal("unexpected writes", got)
	}
}
