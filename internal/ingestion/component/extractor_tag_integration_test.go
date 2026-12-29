//go:build integration

package component

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/dao"
	"multirag/internal/engine/redis"
	"multirag/internal/entity"
	serverconfig "multirag/internal/server/config"

	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport"
	"multirag/internal/tokenizer"
)

func TestExtractorTagFileAndLLMLive(t *testing.T) {
	requireTokenizerPool(t)
	journal := testsupport.NewCase(t)
	dsn := os.Getenv("MULTIRAG_GO_PATCH_TEST_POSTGRES")
	conn, err := url.Parse(dsn)
	if err != nil || conn.Hostname() != "127.0.0.1" || !strings.HasPrefix(conn.Path, "/multirag_test_tagger_") {
		t.Fatal("dedicated loopback tag test database required")
	}
	minioHost := os.Getenv("MULTIRAG_GO_PATCH_TEST_MINIO")
	minioIP, _, err := net.SplitHostPort(minioHost)
	if err != nil || minioIP != "127.0.0.1" {
		t.Fatal("owned MinIO required")
	}
	redisIP, port, err := net.SplitHostPort(os.Getenv("MULTIRAG_GO_PATCH_TEST_REDIS"))
	if err != nil || redisIP != "127.0.0.1" || redis.Get() != nil {
		t.Fatal("owned Redis required")
	}
	redisPort, err := strconv.Atoi(port)
	if err != nil {
		t.Fatal(err)
	}
	if err := redis.InitWithConfig(t.Context(), serverconfig.RedisConfig{Host: redisIP, Port: redisPort, DB: 6}); err != nil {
		t.Fatal("Redis init failed")
	}
	t.Cleanup(func() {
		if err := redis.Close(); err != nil {
			t.Error(err)
		}
	})
	cache := redis.Get().GetClient()
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("database open failed")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() {
		dao.DB = old
		if err := pool.Close(); err != nil {
			t.Error(err)
		}
	})
	journal.Event("reserve-tag-sql", map[string]any{"database": conn.Path, "tenant": "tenant", "doc": "doc", "file": "source"})
	if err := db.AutoMigrate(&entity.Document{}, &entity.File{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	store, err := storage.NewMinioStorage(serverconfig.MinioConfig{Host: minioHost, User: os.Getenv("MULTIRAG_GO_PATCH_TEST_MINIO_USER"), Password: os.Getenv("MULTIRAG_GO_PATCH_TEST_MINIO_PASSWORD")})
	if err != nil {
		t.Fatal("MinIO init failed")
	}
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(previous); store.Close() })
	var nonce [8]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		t.Fatal(err)
	}
	bucket := fmt.Sprintf("tags-%x", nonce)
	if _, err := rand.Read(nonce[:]); err != nil {
		t.Fatal(err)
	}
	modelKey := fmt.Sprintf("%x", nonce)
	journal.Event("reserve-tag-storage", map[string]any{"bucket": bucket, "key": "examples.csv"})
	if store.BucketExists(t.Context(), bucket) {
		t.Fatal("bucket collision")
	}
	content := []byte("\"RAGFlow, the guide\",\"RAG,ops.example\"")
	seedTagSource(t, db, bucket, content)
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(t.Context()), 30*time.Second)
		defer cancel()
		if err := store.Remove(cleanup, bucket, "examples.csv"); err != nil {
			t.Error(err)
		}
		if err := store.RemoveBucket(cleanup, bucket); err != nil {
			t.Error(err)
		}
		if store.BucketExists(cleanup, bucket) {
			t.Error("bucket survived cleanup")
		}
		journal.Event("tag-bucket-absent", map[string]any{"bucket": bucket})
	})
	if err := store.Put(t.Context(), bucket, "examples.csv", content); err != nil {
		t.Fatal(err)
	}
	id := "00112233445566778899aabbccddeeff"
	var calls atomic.Int32
	instance := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Model    string
			Messages []struct{ Role, Content string }
		}
		if r.URL.Path != "/v1/chat/completions" || r.Method != http.MethodPost || r.Header.Get("Authorization") != "Bearer "+modelKey || json.NewDecoder(r.Body).Decode(&req) != nil || req.Model != "gpt-4o-mini" || len(req.Messages) != 2 {
			t.Error("unexpected model request")
			w.WriteHeader(400)
			return
		}
		metadata := strings.Contains(req.Messages[0].Content, "Metadata extraction expert")
		if (metadata && (!strings.Contains(req.Messages[0].Content, "orchard") || !strings.Contains(req.Messages[0].Content, "RAG") || strings.TrimSpace(req.Messages[1].Content) != "Output:")) || (!metadata && req.Messages[1].Content != "orchard") {
			t.Error("unexpected provider prompt")
			w.WriteHeader(400)
			return
		}
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"id":"test","model":"gpt-4o-mini","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"{\"RAG\":7}"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}`)
	}))
	for _, record := range []any{
		&entity.TenantModelProvider{ID: "provider", TenantID: "tenant", ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: "instance", ProviderID: "provider", InstanceName: "east", APIKey: modelKey, Status: "active", Extra: fmt.Sprintf(`{"region":"default","base_url":"%s/v1/"}`, instance.URL)},
		&entity.TenantModel{ID: id, ProviderID: "provider", InstanceID: "instance", ModelName: "gpt-4o-mini", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: `{"max_tokens":1024,"model_types":["chat"]}`},
	} {
		if err := db.Create(record).Error; err != nil {
			t.Fatal(err)
		}
	}
	ctx := tokenizer.WithRunUsage(WithTaskDocument(t.Context(), "reader", "kb", "doc", service.ResolveIngestionModel))
	raw, err := NewExtractorComponent(map[string]any{"auto_tags": 2, "tag_file_id": "source", "llm_id": id})
	if err != nil {
		t.Fatal(err)
	}
	node := raw.(*ExtractorComponent)
	index := node.resolveTagSource(ctx, db, "English")
	if index == nil || index != node.resolveTagSource(ctx, db, "English") || index == node.resolveTagSource(ctx, db, "Dutch") {
		t.Fatal("file cache did not isolate languages")
	}
	examples := []map[string]any{{"content_with_weight": "RAGFlow, the guide"}, {"text": "orchard"}}
	invoke := func() []map[string]any {
		t.Helper()
		out, err := node.Invoke(ctx, db, map[string]any{"lang": "English", "chunks": examples})
		if err != nil {
			t.Fatal(err)
		}
		return out["chunks"].([]map[string]any)
	}
	const pattern = "extractor:tags:*"
	if keys, err := cache.Keys(ctx, pattern).Result(); err != nil || len(keys) != 0 {
		t.Fatal("dedicated empty Redis required")
	}
	journal.Event("reserve-tag-cache", map[string]any{"keyspace": pattern, "scope": "private Redis DB 6"})
	t.Cleanup(func() {
		c, stop := context.WithTimeout(context.Background(), 10*time.Second)
		defer stop()
		keys, err := cache.Keys(c, pattern).Result()
		if err != nil {
			t.Error(err)
			return
		}
		if len(keys) > 0 {
			if err := cache.Del(c, keys...).Err(); err != nil {
				t.Error(err)
			}
		}
		if rest, err := cache.Keys(c, pattern).Result(); err != nil || len(rest) != 0 {
			t.Error("cache survived cleanup")
			return
		}
		journal.Event("tag-cache-absent", map[string]any{"removed": len(keys)})
	})
	for range 2 {
		rows := invoke()
		if !reflect.DeepEqual(rows[0]["tag_feas"], map[string]int{"RAG": 1, "ops_example": 1}) || !reflect.DeepEqual(rows[1]["tag_feas"], map[string]int{"RAG": 7}) || calls.Load() != 1 {
			t.Fatal("wrong tag result", rows, calls.Load())
		}
	}
	if _, _, total, n := tokenizer.GetRunUsage(ctx).Snapshot(); total != 3 || n != 1 {
		t.Fatal("usage", total, n)
	}
	keys, err := cache.Keys(ctx, pattern).Result()
	if err != nil || len(keys) != 1 {
		t.Fatal("missing cached prediction")
	}
	ttl, err := cache.TTL(ctx, keys[0]).Result()
	if err != nil || ttl > 24*time.Hour || ttl < 24*time.Hour-time.Minute {
		t.Fatal(ttl, err)
	}
	if err := db.Model(&entity.TenantModelInstance{}).Where("id=?", "instance").Update("status", "inactive").Error; err != nil {
		t.Fatal(err)
	}
	const alt = "ff112233445566778899aabbccddeeff"
	for _, record := range []any{
		&entity.TenantModelInstance{ID: "second", ProviderID: "provider", InstanceName: "west", APIKey: modelKey, Status: "active", Extra: fmt.Sprintf(`{"region":"default","base_url":"%s/v1/"}`, instance.URL)},
		&entity.TenantModel{ID: alt, ProviderID: "provider", InstanceID: "second", ModelName: "gpt-4o-mini", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: `{"max_tokens":1024,"model_types":["chat"]}`},
	} {
		if err := db.Create(record).Error; err != nil {
			t.Fatal(err)
		}
	}
	setDefault := func(id string) {
		t.Helper()
		r := db.Model(&entity.Tenant{}).Where("id=?", "tenant").UpdateColumn("tenant_llm_id", id)
		if r.Error != nil || r.RowsAffected != 1 {
			t.Fatal(r.Error, r.RowsAffected)
		}
	}
	setDefault(alt)
	if rows := invoke(); rows[1]["tag_feas"] != nil || calls.Load() != 1 {
		t.Fatal("revoked model reused cached output")
	}
	node.Param.LLMID = ""
	for range 2 {
		if rows := invoke(); !reflect.DeepEqual(rows[1]["tag_feas"], map[string]int{"RAG": 7}) || calls.Load() != 2 {
			t.Fatal("default not isolated", rows, calls.Load())
		}
	}
	if keys, err := cache.Keys(ctx, pattern).Result(); err != nil || len(keys) != 2 {
		t.Fatal("default tag cache", len(keys), err)
	}
	if _, _, total, n := tokenizer.GetRunUsage(ctx).Snapshot(); total != 6 || n != 2 {
		t.Fatal(total, n)
	}
	// Legacy name and explicit ID refer to the same authorized instance.
	if err := db.Model(&entity.Tenant{}).Where("id=?", "tenant").UpdateColumns(map[string]any{"tenant_llm_id": nil, "llm_id": "gpt-4o-mini@west@OpenAI"}).Error; err != nil {
		t.Fatal(err)
	}
	if rows := invoke(); !reflect.DeepEqual(rows[1]["tag_feas"], map[string]int{"RAG": 7}) || calls.Load() != 2 {
		t.Fatal("legacy default lost registration", rows, calls.Load())
	}
	setDefault(id)
	if rows := invoke(); rows[1]["tag_feas"] != nil || calls.Load() != 2 {
		t.Fatal("disabled default reused earlier result")
	}
	replacement := []byte("\"RAGFlow, the guide\",replaced")
	if err := store.Put(t.Context(), bucket, "examples.csv", replacement); err != nil {
		t.Fatal(err)
	}
	if err := db.Model(&entity.File{}).Where("id=?", "source").Updates(map[string]any{"size": len(replacement), "update_time": time.Now().UnixMilli() + 1000}).Error; err != nil {
		t.Fatal(err)
	}
	if rows := invoke(); !reflect.DeepEqual(rows[0]["tag_feas"], map[string]int{"replaced": 1}) {
		t.Fatal("stale index", rows[0])
	}
	if err := db.Model(&entity.File{}).Where("id=?", "source").Update("tenant_id", "other").Error; err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(invoke(), examples) {
		t.Fatal("cross-tenant tag source")
	}
	if err := db.Delete(&entity.File{}, "id=?", "source").Error; err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(invoke(), examples) || calls.Load() != 2 {
		t.Fatal("deleted source reached provider")
	}

	// Use the second active instance to prove that metadata hits reauthorize
	// through the model directory before consulting the cached result.
	extractor, err := NewExtractorComponent(map[string]any{"enable_metadata": 1, "metadata": []any{map[string]any{"key": "RAG", "type": "number"}}, "llm_id": alt})
	if err != nil {
		t.Fatal(err)
	}
	const metadataPattern = "extractor:metadata:*"
	if count, err := cache.Keys(ctx, metadataPattern).Result(); err != nil || len(count) > 0 {
		t.Fatal("metadata cache is not private")
	}
	journal.Event("reserve-extractor-metadata-cache", map[string]any{"pattern": metadataPattern})
	t.Cleanup(func() {
		c, cancel := context.WithTimeout(context.Background(), time.Second*5)
		defer cancel()
		keys, err := cache.Keys(c, metadataPattern).Result()
		if err != nil {
			t.Error(err)
			return
		}
		if len(keys) > 0 {
			if err := cache.Del(c, keys...).Err(); err != nil {
				t.Error(err)
			}
		}
		if rest, err := cache.Keys(c, metadataPattern).Result(); err != nil || len(rest) != 0 {
			t.Error("metadata cache survived cleanup")
		}
		journal.Event("metadata-cache-absent", map[string]any{"removed": len(keys)})
	})
	payload := map[string]any{"chunks": []map[string]any{{"text": "orchard"}}}
	for range 2 {
		result, err := extractor.Invoke(ctx, db, payload)
		if err != nil {
			t.Fatal(err)
		}
		meta := result["chunks"].([]map[string]any)[0]["metadata"]
		if !reflect.DeepEqual(meta, map[string]any{"RAG": float64(7)}) {
			t.Fatal(meta)
		}
	}
	metaKeys, err := cache.Keys(ctx, metadataPattern).Result()
	if err != nil || len(metaKeys) != 1 || calls.Load() != 3 {
		t.Fatal("metadata cache miss or collision", err, calls.Load())
	}
	if ttl, err := cache.TTL(ctx, metaKeys[0]).Result(); err != nil || ttl <= 24*time.Hour-time.Minute || ttl > 24*time.Hour {
		t.Fatal(ttl, err)
	}
	if _, _, total, n := tokenizer.GetRunUsage(ctx).Snapshot(); total != 9 || n != 3 {
		t.Fatal(total, n)
	}
	// Expire just our own entry deterministically, without waiting a day or
	// sleeping on the provider path. A miss refreshes it and bills once.
	if expired, err := cache.PExpireAt(ctx, metaKeys[0], time.Unix(1, 0)).Result(); err != nil || !expired {
		t.Fatal("expire metadata", expired, err)
	}
	if count, err := cache.Exists(ctx, metaKeys[0]).Result(); err != nil || count != 0 {
		t.Fatal("metadata still present", count, err)
	}
	for range 2 {
		result, err := extractor.Invoke(ctx, db, payload)
		if err != nil || !reflect.DeepEqual(result["chunks"].([]map[string]any)[0]["metadata"], map[string]any{"RAG": float64(7)}) {
			t.Fatal("refresh metadata", err)
		}
	}
	if _, _, total, n := tokenizer.GetRunUsage(ctx).Snapshot(); calls.Load() != 4 || total != 12 || n != 4 {
		t.Fatal("refresh usage", calls.Load(), total, n)
	}
	if ttl, err := cache.TTL(ctx, metaKeys[0]).Result(); err != nil || ttl <= 24*time.Hour-time.Minute || ttl > 24*time.Hour {
		t.Fatal("missing refreshed entry", ttl, err)
	}
	if res := db.Model(&entity.TenantModelInstance{}).Where("id=?", "second").Update("status", "inactive"); res.Error != nil || res.RowsAffected != 1 {
		t.Fatal("revoke second instance", res.Error)
	}
	if result, err := extractor.Invoke(ctx, db, payload); err == nil || result != nil || calls.Load() != 4 {
		t.Fatal("revoked instance bypassed authorization")
	}
}
