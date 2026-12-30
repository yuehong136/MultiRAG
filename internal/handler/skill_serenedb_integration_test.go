//go:build integration

package handler_test

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/server"
	"multirag/internal/server/config"
	"multirag/internal/service"
	"multirag/internal/skills"
	"multirag/internal/storage"
	"multirag/internal/testsupport/modelhttp"
	"multirag/internal/testsupport/scratch"
)

func TestSereneDBSkillCoreHTTP(t *testing.T) {
	dsn := os.Getenv("SERENEDB_TEST_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("requires a dedicated SERENEDB_TEST_DSN")
		}
		t.Skip("requires a dedicated SERENEDB_TEST_DSN")
	}
	t.Setenv("SERENEDB_DSN", dsn)
	t.Setenv("SKILLS_API_PROTOCOL", server.SkillsCoreProtocol)
	t.Setenv("DISABLE_SDK", "")
	defer modelhttp.RouteFixtures()()
	var fail atomic.Bool
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if fail.Load() {
			http.Error(w, "fixture offline", 400)
			return
		}
		var body struct{ Input []string }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Input) == 0 {
			t.Errorf("bad embedding payload: %v", err)
			w.WriteHeader(400)
			return
		}
		items := make([]map[string]any, len(body.Input))
		for i := range items {
			items[i] = map[string]any{"object": "embedding", "index": i, "embedding": []float64{1, 0, 0, 0}}
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{"object": "list", "data": items, "usage": map[string]int{"total_tokens": len(items)}})
	}))
	defer provider.Close()
	f := scratch.New(t)
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(common.InitLogger("error", common.FileOutput{}, ""))
	old := dao.DB
	dao.DB = f.DB
	defer func() { dao.DB = old }()
	oldIndex, oldBlobs := service.SkillCoreResources()
	defer service.SetSkillCoreResources(oldIndex, oldBlobs)
	factory := storage.GetStorageFactory()
	defer factory.SetStorage(factory.GetStorage())
	factory.SetStorage(f.Store)
	must(f.DB.AutoMigrate(&entity.Tenant{}, &entity.TenantLLM{}, &entity.APIToken{}, &entity.File{}, &entity.File2Document{}, &entity.User{}, &entity.UserTenant{}))
	owner := strings.ReplaceAll(uuid.NewString(), "-", "")
	key := uuid.NewString()
	other := uuid.NewString()
	kind, name, base := "embedding", "text-embedding-3-small", provider.URL+"/v1"
	ref := name + "@OpenAI"
	must(f.DB.Create(&entity.Tenant{ID: owner, EmbdID: ref}).Error)
	must(f.DB.Create(&entity.TenantLLM{TenantID: owner, LLMFactory: "OpenAI", LLMName: &name, ModelType: &kind, APIKey: &key, APIBase: &base, Status: "1"}).Error)
	must(f.DB.Create(&entity.APIToken{TenantID: owner, Token: key}).Error)
	must(f.DB.Create(&entity.APIToken{TenantID: "other", Token: other}).Error)
	store, err := skills.NewObjectStore(&f.Config.MinIO)
	must(err)
	cfg := config.DocEngineConfig{Type: config.EngineSereneDB, SereneDB: &config.SereneDBConfig{}}
	route, stop := newLiveSkillRoutes(t, f.DB, cfg, server.GetSecretKey(), store)
	defer stop()
	ts := httptest.NewServer(route)
	defer ts.Close()
	cl := ts.Client()
	cl.Timeout = 30 * time.Second
	type obj = map[string]any
	call := func(token, path string, payload obj, success bool) obj {
		t.Helper()
		var buf bytes.Buffer
		contentType := "application/json"
		if path == "/files" {
			w := multipart.NewWriter(&buf)
			must(w.WriteField("parent_id", payload["parent_id"].(string)))
			file, err := w.CreateFormFile("file", "orange/1.0.0/SKILL.md")
			must(err)
			_, err = io.WriteString(file, "---\nname: orange\ndescription: orange 松鼠\n---\nOrange instructions")
			must(err)
			must(w.Close())
			contentType = w.FormDataContentType()
		} else {
			must(json.NewEncoder(&buf).Encode(payload))
		}
		req, err := http.NewRequestWithContext(t.Context(), "POST", ts.URL+"/api/v1"+path, &buf)
		must(err)
		req.Header.Set("Content-Type", contentType)
		req.Header.Set("Authorization", "Bearer "+token)
		res, err := cl.Do(req)
		must(err)
		defer res.Body.Close()
		var response struct {
			Code    int
			Data    any
			Message string
		}
		must(json.NewDecoder(res.Body).Decode(&response))
		if (res.StatusCode == 200 && response.Code == 0) != success {
			t.Fatalf("path %s code %d/%d: %s", path, res.StatusCode, response.Code, response.Message)
		}
		data, _ := response.Data.(obj)
		return data
	}
	call("unauthorized", "/skill-core/spaces", obj{"name": "blocked"}, false)
	space := call(key, "/skill-core/spaces", obj{"name": "课题库"}, true)
	id := space["id"].(string)
	logical := "skill_" + owner + "_" + id
	index, _ := service.SkillCoreResources()
	if _, ok := index.(*engine.SkillSereneDB); !ok {
		t.Fatal("wrong skill engine")
	}
	defer func() {
		if err := index.DropTable(context.Background(), logical); err != nil {
			t.Error(err)
		}
	}()
	configure := func(weight float64) {
		call(key, "/skill-core/config", obj{"space_id": id, "embd_id": ref, "vector_similarity_weight": weight, "similarity_threshold": 0, "top_k": 20}, true)
	}
	configure(0)
	call(key, "/files", obj{"parent_id": space["folder_id"]}, true)
	build := obj{"space_id": id}
	search := obj{"space_id": id, "query": "orange"}
	call(key, "/skill-core/reindex", build, true)
	caller, err := sql.Open("postgres", dsn)
	must(err)
	defer caller.Close()
	digest := sha256.Sum256([]byte(logical))
	manifest := fmt.Sprintf("skgo_%x", digest[:12])
	generation := func() string {
		t.Helper()
		var count int
		var tag string
		must(caller.QueryRow("SELECT tag FROM " + manifest + " WHERE id='current'").Scan(&tag))
		if !regexp.MustCompile("^[a-f0-9]{24}$").MatchString(tag) {
			t.Fatal("invalid generation")
		}
		must(caller.QueryRow("SELECT count(*) FROM " + manifest + "_" + tag + " WHERE embedding IS NOT NULL AND tokens LIKE '%orange%'").Scan(&count))
		if count != 1 {
			t.Fatal("expected one published skill", count)
		}
		must(f.Read.QueryRow("SELECT count(*) FROM usr_ai.t_ai_go_skill_spaces WHERE tenant_id=$1 AND id=$2", owner, id).Scan(&count))
		if count != 1 || len(f.ObjectKeys(t)) == 0 {
			t.Fatal("incomplete skill publication")
		}
		return tag
	}
	original := generation()
	verify := func(mode string) {
		t.Helper()
		got := call(key, "/skill-core/search", search, true)
		if got["total"] != float64(1) || got["search_type"] != mode || !strings.Contains(fmt.Sprint(got["skills"]), "orange") {
			t.Fatal(mode, got)
		}
	}
	verify("keyword")
	call(other, "/skill-core/search", search, false)
	call(other, "/skill-core/reindex", build, false)
	fail.Store(true)
	call(key, "/skill-core/reindex", build, false)
	verify("keyword")
	if generation() != original {
		t.Fatal("failed generation became visible")
	}
	fail.Store(false)
	call(key, "/skill-core/reindex", build, true)
	if generation() == original {
		t.Fatal("new generation was not published")
	}
	configure(1)
	verify("vector")
	configure(.4)
	verify("hybrid")
}
