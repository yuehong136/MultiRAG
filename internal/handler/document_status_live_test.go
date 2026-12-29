package handler_test

import (
	serverconfig "multirag/internal/server/config"
	datasetsvc "multirag/internal/service/dataset"
	docsvc "multirag/internal/service/document"

	"context"
	"database/sql"
	"encoding/json"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/dao"
	esengine "multirag/internal/engine/elasticsearch"
	"multirag/internal/handler"
	"multirag/internal/router"
	"multirag/internal/server"
	"multirag/internal/server/local"

	"multirag/internal/service/chunk"
	"multirag/internal/tokenizer"

	"github.com/gin-gonic/gin"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	gormlog "gorm.io/gorm/logger"
	"multirag/internal/engine"
	infengine "multirag/internal/engine/infinity"
	milvusengine "multirag/internal/engine/milvus"
)

type liveDocumentStatusConfig struct {
	SecretKey     string
	Database      serverconfig.DatabaseConfig
	InfinityURI   string
	InfinityDB    string
	EngineType    serverconfig.EngineType
	Milvus        serverconfig.MilvusConfig
	Elasticsearch serverconfig.ElasticsearchConfig
}

// This private signing key avoids writing the global system Redis secret.
// Requests below still use the real SQL API-token authentication fallback.
type statusSigningStore struct{ secret string }

func (s statusSigningStore) Get(context.Context, string) (string, error)           { return s.secret, nil }
func (statusSigningStore) Set(context.Context, string, string, time.Duration) bool { return true }
func (statusSigningStore) SetNX(context.Context, string, string, time.Duration) (bool, error) {
	return true, nil
}

func TestDocumentStatusLiveServer(t *testing.T) {
	configPath := os.Getenv("MULTIRAG_STATUS_LIVE_CONFIG")
	if configPath == "" {
		t.Skip("live harness is driven by the Python scratch integration fixture")
	}
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatal(err)
	}
	var cfg liveDocumentStatusConfig
	if err := json.Unmarshal(data, &cfg); err != nil {
		t.Fatal(err)
	}
	dsn, err := dao.PostgresDSN(cfg.Database)
	if err != nil {
		t.Fatal(err)
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: gormlog.Default.LogMode(gormlog.Silent)})
	if err != nil {
		t.Fatal("scratch PostgreSQL connection failed")
	}
	dao.DB = db
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	connections := []*sql.Conn{}
	for i := 0; i < 3; i++ {
		conn, err := pool.Conn(context.Background())
		if err != nil {
			t.Fatal(err)
		}
		connections = append(connections, conn)
		var path string
		if err := conn.QueryRowContext(context.Background(), "SHOW search_path").Scan(&path); err != nil || !strings.Contains(path, "usr_ai") {
			t.Fatal("pooled schema mismatch")
		}
	}
	for _, conn := range connections {
		conn.Close()
	}
	t.Log("three concurrently held PostgreSQL connections resolve usr_ai")
	var store engine.DocEngine
	switch cfg.EngineType {
	case serverconfig.EngineElasticsearch:
		store, err = esengine.NewEngine(cfg.Elasticsearch)
		if err == nil && os.Getenv("RAG_DICT_PATH") != "" {
			err = tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 1, DictPath: os.Getenv("RAG_DICT_PATH")})
			defer tokenizer.Close()
		}
	case serverconfig.EngineInfinity:
		store, err = infengine.NewEngine(serverconfig.InfinityConfig{URI: cfg.InfinityURI, DBName: cfg.InfinityDB})
	case serverconfig.EngineMilvus:
		store, err = milvusengine.NewEngine(cfg.Milvus)
	}
	if err != nil {
		t.Fatal(err)
	}
	if store != nil {
		defer store.Close()
	}
	if err := server.InitVariables(t.Context(), statusSigningStore{secret: cfg.SecretKey}); err != nil {
		t.Fatal(err)
	}
	local.InitAdminStatus(0, "isolated task acceptance")
	gin.SetMode(gin.ReleaseMode)
	engine := gin.New()
	engine.Use(gin.Recovery())
	documentHandler := handler.NewDocumentHandler(docsvc.NewDocumentStatusService(db, store, cfg.EngineType))
	appRouter := router.NewRouter(handler.NewAuthHandler(), nil, nil, documentHandler, handler.NewDatasetsHandler(datasetsvc.NewDatasetService(), store), nil, nil, nil, handler.NewChunkHandler(chunk.NewChunkService(store), nil), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil)
	appRouter.Setup(engine)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	httpServer := &http.Server{Handler: engine, ReadHeaderTimeout: 5 * time.Second}
	done := make(chan error, 1)
	go func() { done <- httpServer.Serve(listener) }()
	if err := os.WriteFile(filepath.Join(filepath.Dir(configPath), "base"), []byte("http://"+listener.Addr().String()), 0600); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(8 * time.Minute)
	for time.Now().Before(deadline) {
		if _, err := os.Stat(filepath.Join(filepath.Dir(configPath), "stop")); err == nil {
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := httpServer.Shutdown(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != http.ErrServerClosed {
		t.Fatal(err)
	}
	t.Log("owned Go HTTP listener and PostgreSQL/index clients closed")
}
