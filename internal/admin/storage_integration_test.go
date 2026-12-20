//go:build integration

package admin

import (
	"encoding/json"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"multirag/internal/cli"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/server"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

// TestAdminStorageCommands runs against a dedicated Postgres database, Redis
// and JetStream. The TLS endpoint only implements Elasticsearch's Info probe.
func TestAdminStorageCommands(t *testing.T) {
	var cfg struct {
		DSN         string
		Redis, Nats int
	}
	path := os.Getenv("MULTIRAG_ADMIN_STORAGE_FIXTURE")
	if path == "" && os.Getenv("REQUIRE_SERVICES") != "1" {
		t.Skip("requires private admin storage fixture")
	}
	data, err := os.ReadFile(path)
	if err != nil || json.Unmarshal(data, &cfg) != nil || !strings.HasPrefix(cfg.DSN, "postgres://127.0.0.1:5432/multirag_batch_g_") {
		t.Fatal("dedicated loopback fixture required")
	}
	db, err := gorm.Open(postgres.Open(cfg.DSN), &gorm.Config{})
	if err != nil {
		t.Fatal(err)
	}
	pool, _ := db.DB()
	defer pool.Close()
	previous := dao.DB
	dao.DB = db
	defer func() { dao.DB = previous }()
	if err = db.AutoMigrate(&entity.User{}); err != nil {
		t.Fatal(err)
	}
	active, access := "1", "session"
	for _, admin := range []bool{true, false} {
		id := strconv.FormatBool(admin)
		if err = db.Create(&entity.User{ID: id, Nickname: id, Email: id + "@example.invalid", Status: &active, AccessToken: &access, IsSuperuser: &admin}).Error; err != nil {
			t.Fatal(err)
		}
	}
	es := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/" || r.Method != "GET" {
			t.Error("unexpected probe")
		}
		w.Header().Set("X-Elastic-Product", "Elasticsearch")
		fmt.Fprint(w, `{"name":"test"}`)
	}))
	defer es.Close()
	if _, err = elasticsearch.NewEngine(&server.ElasticsearchConfig{Hosts: es.URL}); err == nil {
		t.Fatal("default TLS trusted private CA")
	}
	dir := t.TempDir()
	ca := filepath.Join(dir, "ca.pem")
	if err = os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: es.Certificate().Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	settings := filepath.Join(dir, "config.yaml")
	if err = os.WriteFile(settings, []byte(fmt.Sprintf("multirag:\n  secret_key: %s\nes:\n  hosts: %s\n  ca_certs: %s\nnats:\n  host: 127.0.0.1\n  port: %d\n", strings.Repeat("t", 44), es.URL, ca, cfg.Nats)), 0600); err != nil {
		t.Fatal(err)
	}
	if err = server.FromConfigFile(settings); err != nil {
		t.Fatal(err)
	}
	if err = server.InitVariables(nil); err != nil {
		t.Fatal(err)
	}
	if err = engine.Init(&server.GetConfig().DocEngine); err != nil {
		t.Fatal(err)
	}
	defer engine.Close()
	if err = redis.Init(&server.RedisConfig{Host: "127.0.0.1", Port: cfg.Redis}); err != nil {
		t.Fatal(err)
	}
	defer redis.Close()
	if err = engine.InitMessageQueueEngine("nats"); err != nil {
		t.Fatal(err)
	}
	queue := engine.GetMessageQueueEngine()
	defer queue.Close()
	store := storage.NewMemoryStorage()
	storage.GetStorageFactory().SetStorage(store)
	defer storage.CloseStorage()
	for bucket, key := range map[string]string{"private": "a/nested", "private2": "foreign"} {
		if err = store.Put(bucket, key, []byte("x")); err != nil {
			t.Fatal(err)
		}
	}
	gin.SetMode(gin.ReleaseMode)
	r := gin.New()
	NewRouter(NewHandler(NewService())).Setup(r)
	srv := httptest.NewServer(r)
	defer srv.Close()
	addr, _ := url.Parse(srv.URL)
	port, _ := strconv.Atoi(addr.Port())
	client, err := cli.NewCLIWithArgs(&cli.ConnectionArgs{AdminMode: true, Host: addr.Hostname(), Port: port})
	if err != nil {
		t.Fatal(err)
	}
	defer client.Cleanup()
	invoke := func(input string) (cli.ResponseIf, error) {
		cmd, err := cli.NewParser(input).Parse(true)
		if err != nil {
			return nil, err
		}
		return client.ExecuteCommand(cmd)
	}
	for _, actor := range []string{"", "false", "true"} {
		token := ""
		if actor != "" {
			token, err = utility.SignUserJWT(actor, server.GetSecretKey())
			if err != nil {
				t.Fatal(err)
			}
		}
		client.AdminServerClient.LoginToken = token
		for _, path := range []string{"store", "cache", "queue", "engine", "bucket/private/objects"} {
			req := httptest.NewRequest("GET", "/api/v1/admin/"+path, nil)
			req.Header.Set("Authorization", token)
			out := httptest.NewRecorder()
			r.ServeHTTP(out, req)
			if want := map[string]int{"": 401, "false": 403, "true": 200}[actor]; out.Code != want {
				t.Fatal(path, actor, out.Code, out.Body.String())
			}
		}
		for _, sql := range []string{"PING STORE;", "PING ENGINE;", "PING CACHE;", "PING MQ;", "LIST BUCKET 'private' OBJECTS;"} {
			result, err := invoke(sql)
			if actor != "true" {
				if err == nil {
					t.Fatal("unauthorized", sql)
				}
				continue
			}
			if err != nil {
				t.Fatal(sql, err)
			}
			if strings.HasPrefix(sql, "LIST") {
				rows := result.(*cli.CommonResponse).Data
				if len(rows) != 1 || rows[0]["object"] != "a/nested" {
					t.Fatal(rows)
				}
			}
		}
	}
	if info, err := queue.ShowMessageQueue(); err != nil || info["consumer_count"] != "0" || info["pending_count"] != "" {
		t.Fatal(info, err)
	}
	if err = queue.InitConsumer("tasks.>"); err != nil {
		t.Fatal(err)
	}
	if info, err := queue.ShowMessageQueue(); err != nil || info["pending_count"] != "0" {
		t.Fatal(info, err)
	}
	if err = storage.CloseStorage(); err != nil {
		t.Fatal(err)
	}
	redis.Close()
	queue.Close()
	es.Close()
	for _, sql := range []string{"PING STORE;", "PING CACHE;", "PING ENGINE;", "PING MQ;", "LIST BUCKET 'private' OBJECTS;"} {
		if _, err := invoke(sql); err == nil {
			t.Error("closed resource reported healthy", sql)
		}
	}
}
