//go:build integration

package admin

import (
	"context"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"github.com/minio/minio-go/v7"
	"github.com/minio/minio-go/v7/pkg/credentials"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"multirag/internal/cli"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/server"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/storage"
	"multirag/internal/testsupport/scratch"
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
	if err != nil || json.Unmarshal(data, &cfg) != nil || cfg.DSN == "" ||
		cfg.Redis <= 0 || cfg.Redis > 65535 || cfg.Nats <= 0 || cfg.Nats > 65535 {
		t.Fatal("dedicated loopback fixture required")
	}
	pg, err := pgx.ParseConfig(cfg.DSN)
	if err != nil || pg.Host != "127.0.0.1" || pg.Port == 0 || len(pg.Fallbacks) != 0 || !strings.HasPrefix(pg.Database, "multirag_batch_g_") {
		t.Fatal("dedicated loopback PostgreSQL database required")
	}
	pool := stdlib.OpenDB(*pg)
	defer pool.Close()
	db, err := gorm.Open(postgres.New(postgres.Config{Conn: pool}), &gorm.Config{})
	if err != nil {
		t.Fatal(err)
	}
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
	if _, err = elasticsearch.NewEngine(serverconfig.ElasticsearchConfig{Hosts: es.URL}); err == nil {
		t.Fatal("default TLS trusted private CA")
	}
	dir := t.TempDir()
	ca := filepath.Join(dir, "ca.pem")
	if err = os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: es.Certificate().Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	settings := filepath.Join(dir, "config.yaml")
	if err = os.WriteFile(settings, []byte(fmt.Sprintf("multirag:\n  secret_key: %s\nes:\n  hosts: %s\n  ca_certs: %s\ningestor: {mq_type: nats}\nnats:\n  host: 127.0.0.1\n  port: %d\n", strings.Repeat("t", 44), es.URL, ca, cfg.Nats)), 0600); err != nil {
		t.Fatal(err)
	}
	if err = server.Init(settings); err != nil {
		t.Fatal(err)
	}
	if err = server.InitVariables(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	if err = engine.Init(); err != nil {
		t.Fatal(err)
	}
	defer engine.Close()
	if err = redis.InitWithConfig(t.Context(), serverconfig.RedisConfig{Host: "127.0.0.1", Port: cfg.Redis}); err != nil {
		t.Fatal(err)
	}
	defer redis.Close()
	if err = engine.InitMessageQueueEngine(); err != nil {
		t.Fatal(err)
	}
	queue := engine.GetMessageQueueEngine()
	defer queue.Close()
	store := storage.NewMemoryStorage()
	storage.GetStorageFactory().SetStorage(store)
	defer storage.CloseStorage()
	for bucket, key := range map[string]string{"private": "a/nested", "private2": "foreign"} {
		if err = store.Put(t.Context(), bucket, key, []byte("x")); err != nil {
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

// The MinIO scratch bucket serves the AWS S3 protocol. The inactive MinIO
// service uses a different endpoint to catch accidental probes or fallback.
func TestAdminS3InventoryScratch(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := f.DB.AutoMigrate(&entity.User{}); err != nil {
		t.Fatal(err)
	}
	active, access := "1", "active"
	for _, admin := range []bool{true, false} {
		id := strconv.FormatBool(admin)
		if err := f.DB.Create(&entity.User{ID: id, Nickname: id, Email: id + "@example.invalid", Status: &active, AccessToken: &access, IsSuperuser: &admin}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.Store.Put(t.Context(), "private", "canary", []byte("stable")); err != nil {
		t.Fatal(err)
	}
	before := f.ObjectKeys(t)
	if len(before) != 1 {
		t.Fatal("scratch snapshot not isolated")
	}
	var inactive atomic.Int32
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		inactive.Add(1)
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer other.Close()
	t.Setenv("STORAGE_IMPL", "AWS_S3")
	t.Setenv("AWS_EC2_METADATA_DISABLED", "true")
	t.Setenv("AWS_ENDPOINT_URL", "")
	t.Setenv("AWS_ENDPOINT_URL_S3", "")
	address := "http://" + f.Config.MinIO.Host
	if f.Config.MinIO.Secure {
		address = "https://" + f.Config.MinIO.Host
	}
	conf, err := json.Marshal(map[string]any{
		"multirag": map[string]any{"secret_key": strings.Repeat("t", 44)},
		"minio":    map[string]any{"host": strings.TrimPrefix(other.URL, "http://")},
		"s3": map[string]any{
			"region_name": "us-east-1", "endpoint_url": address, "addressing_style": "path",
			"bucket": f.Bucket, "access_key": f.Config.MinIO.User, "secret_key": f.Config.MinIO.Password,
		},
	})
	path := filepath.Join(t.TempDir(), "private.json")
	if err != nil || os.WriteFile(path, conf, 0600) != nil {
		t.Fatal("scratch configuration")
	}
	if err := server.Init(path); err != nil {
		t.Fatal("server configuration failed")
	}
	if err := server.InitVariables(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	cfg := server.GetConfig().StorageEngine().S3
	if cfg == nil || cfg.EndpointURL != address || cfg.Bucket != f.Bucket || server.GetConfig().StorageEngine().Type != serverconfig.StorageS3 {
		t.Fatal("active S3 settings mismatch")
	}
	store, err := storage.NewS3Storage(t.Context(), *cfg)
	if err != nil {
		t.Fatal("create S3 storage")
	}
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(old); _ = store.Close() })
	for _, tc := range []struct {
		bucket string
		ok     bool
	}{{f.Bucket, true}, {"", true}, {f.Bucket + "-missing", false}} {
		copyCfg := *cfg
		copyCfg.Bucket = tc.bucket
		probe, err := storage.NewS3Storage(t.Context(), copyCfg)
		if err != nil {
			t.Fatal("create S3 probe")
		}
		ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
		ok := probe.Health(ctx)
		cancel()
		_ = probe.Close()
		if ok != tc.ok {
			t.Fatal("S3 read probe mismatch")
		}
	}
	raw, err := minio.New(f.Config.MinIO.Host, &minio.Options{Creds: credentials.NewStaticV4(f.Config.MinIO.User, f.Config.MinIO.Password, ""), Secure: f.Config.MinIO.Secure})
	if err != nil {
		t.Fatal("readback client")
	}
	if exists, err := raw.BucketExists(t.Context(), f.Bucket+"-missing"); err != nil || exists {
		t.Fatal("probe created an absent bucket")
	}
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
	for _, actor := range []string{"", "false", "true"} {
		token := ""
		if actor != "" {
			token, err = utility.SignUserJWT(actor, server.GetSecretKey())
			if err != nil {
				t.Fatal(err)
			}
		}
		client.AdminServerClient.LoginToken = token
		for _, route := range []string{"configs", "services", "service_types/storage_engine", "services/s3", "services/0", "services/9999", "services/inactive", "services/s3%2Fextra"} {
			req := httptest.NewRequest(http.MethodGet, "/api/v1/admin/"+route, nil)
			req.Header.Set("Authorization", token)
			out := httptest.NewRecorder()
			r.ServeHTTP(out, req)
			want := map[string]int{"": 401, "false": 403, "true": 200}[actor]
			if want == 200 && strings.HasPrefix(route, "services/") && route != "services/s3" {
				want = 404
			}
			if out.Code != want {
				t.Fatalf("%s actor=%q HTTP %d", route, actor, out.Code)
			}
			body := out.Body.String()
			if strings.Contains(body, f.Bucket) || strings.Contains(body, f.Config.MinIO.Password) || strings.Contains(body, "minio") {
				t.Fatal("private inventory leaked")
			}
			if want != 200 {
				continue
			}
			if out.Header().Get("Cache-Control") != "no-store" {
				t.Fatal("inventory must not be cached", route)
			}
			if route == "configs" {
				if !strings.Contains(body, "\"s3\"") || strings.Contains(body, "secret_key") || strings.Contains(body, "access_key") || strings.Contains(body, "password") {
					t.Fatal("invalid configuration output")
				}
				continue
			}
			if !strings.Contains(body, "\"s3\"") || !strings.Contains(body, "\"alive\"") {
				t.Fatalf("unexpected active service on %s", route)
			}
			if strings.Contains(body, "\"id\":") || strings.Contains(body, "\"extra\":") || !strings.Contains(body, "\"type\":\"storage_engine\"") || !strings.Contains(body, "\"elapsed\":\"") {
				t.Fatal("invalid status projection")
			}
		}
		for _, method := range []string{http.MethodDelete, http.MethodPut, http.MethodPost} {
			for _, name := range []string{"s3", "0", "unknown"} {
				req := httptest.NewRequest(method, "/api/v1/admin/services/"+name, nil)
				req.Header.Set("Authorization", token)
				out := httptest.NewRecorder()
				r.ServeHTTP(out, req)
				want := map[string]int{"": 401, "false": 403, "true": 501}[actor]
				if actor == "true" && name != "s3" {
					want = 404
				}
				if out.Code != want {
					t.Fatalf("method %s service %s actor %q HTTP %d", method, name, actor, out.Code)
				}
			}
		}
		for _, statement := range []string{"LIST SERVICES;", "SHOW SERVICE 's3';"} {
			cmd, err := cli.NewParser(statement).Parse(true)
			if err != nil {
				t.Fatal(err)
			}
			result, err := client.ExecuteCommand(cmd)
			if actor != "true" {
				if err == nil {
					t.Fatal("unauthorized CLI access")
				}
				continue
			}
			if err != nil {
				t.Fatal("admin command failed", statement, err)
			}
			data, err := json.Marshal(result)
			if err != nil || !strings.Contains(string(data), "s3") || !strings.Contains(string(data), "alive") || strings.Contains(string(data), f.Bucket) {
				t.Fatalf("incorrect CLI receipt for %q", statement)
			}
		}
	}
	if inactive.Load() != 0 {
		t.Fatal("inactive MinIO was probed")
	}
	f.ReadObject(t, "private", "canary", []byte("stable"))
	if !slices.Equal(before, f.ObjectKeys(t)) {
		t.Fatal("monitoring mutated objects")
	}
}

func TestS3ProbeUsesHeadAndStopsOnCancellation(t *testing.T) {
	var calls atomic.Int32
	endpoint := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != http.MethodHead || r.URL.Path != "/restricted" {
			t.Error("expected only a bucket HEAD")
		}
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	defer endpoint.Close()
	store, err := storage.NewS3Storage(t.Context(), serverconfig.S3Config{AccessKey: "test", SecretKey: "test", Region: "us-east-1", EndpointURL: endpoint.URL, AddressingStyle: "path", Bucket: "restricted"})
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if store.Health(ctx) || calls.Load() != 0 {
		t.Fatal("cancelled probe was sent")
	}
	if store.Health(t.Context()) || calls.Load() != 1 {
		t.Fatalf("transient response retried or accepted, calls=%d", calls.Load())
	}
}
