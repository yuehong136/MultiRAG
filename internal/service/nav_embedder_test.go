package service

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/glebarez/sqlite"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/entity"
	"multirag/internal/testsupport"
)

func navigationProvider(t *testing.T, handler http.Handler) navigationModels {
	t.Helper()
	db, err := gorm.Open(sqlite.Open(":memory:"), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	raw, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	raw.SetMaxOpenConns(1)
	t.Cleanup(func() {
		if err := raw.Close(); err != nil {
			t.Error(err)
		}
	})
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.TenantLLM{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	endpoint := testsupport.NewHTTP(t, handler)
	extra, err := EncodeProviderInstanceExtra("default", endpoint.URL+"/v1")
	if err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, v := range []any{
		&entity.Tenant{ID: "team", Status: &active}, &entity.Tenant{ID: "other", Status: &active},
		&entity.TenantModelProvider{ID: "p", TenantID: "team", ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: "conn", ProviderID: "p", APIKey: "local-only", Status: "active", InstanceName: "default", Extra: extra},
		&entity.TenantModel{ID: strings.Repeat("a", 32), ProviderID: "p", InstanceID: "conn", ModelName: "text-embedding-3-small", ModelType: int(entity.ModelTypeFromString("embedding")), Status: "active", Extra: `{"max_tokens":0}`},
		&entity.TenantModel{ID: strings.Repeat("b", 32), ProviderID: "p", InstanceID: "conn", ModelName: "gpt-4o-mini", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: `{"max_tokens":4096}`},
	} {
		if err := db.Create(v).Error; err != nil {
			t.Fatal(err)
		}
	}
	return navigationModels{db}
}

func TestNavigationEmbedderUsesAuthorizedConnection(t *testing.T) {
	var calls atomic.Int32
	models := navigationProvider(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body struct {
			Model string
			Input []string
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Model != "text-embedding-3-small" || !slices.Equal(body.Input, []string{"routing"}) || r.Header.Get("Authorization") != "Bearer local-only" || r.URL.Path != "/v1/embeddings" {
			t.Error("embedding binding", err, body, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"object":"list","data":[{"index":0,"embedding":[0.5,0.5]}]}`))
	}))
	id := strings.Repeat("a", 32)
	kb := entity.Knowledgebase{TenantID: "team", TenantEmbdID: &id}
	for _, query := range []bool{false, true} {
		actual, err := models.Embed(t.Context(), &kb, "routing", query)
		if err != nil || !slices.Equal(actual, []float32{.5, .5}) {
			t.Fatal(actual, err)
		}
	}
	kb.TenantID = "other"
	if _, err := models.Embed(t.Context(), &kb, "routing", true); err == nil {
		t.Fatal("foreign model")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := models.Embed(ctx, &kb, "routing", false); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if calls.Load() != 2 {
		t.Fatal(calls.Load())
	}
}
