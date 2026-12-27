package service

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/testsupport"
)

// This case uses only the explicitly owned TCP scratch database. The independent
// SQL connection verifies fixtures, failed-call side effects and exact cleanup.
func TestAfteraabModelBindingsSQLHTTP(t *testing.T) {
	configPath := os.Getenv("MULTIRAG_AFTERAAB_M_CONFIG")
	if configPath == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned M SQL config required")
		}
		t.Skip("owned M SQL config required")
	}
	journal := testsupport.NewCase(t)
	raw, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatal("owned M SQL config unavailable")
	}
	var cfg struct {
		Host, User, Password, Database string
		Port                           int
	}
	if json.Unmarshal(raw, &cfg) != nil || cfg.Host != "127.0.0.1" || cfg.Port < 1 || cfg.Port > 65535 || cfg.Database != "multirag_go_models_afteraab_m_20261029" {
		t.Fatal("exact owned M TCP database required")
	}
	endpoint := url.URL{Scheme: "postgres", User: url.UserPassword(cfg.User, cfg.Password), Host: net.JoinHostPort(cfg.Host, fmt.Sprint(cfg.Port)), Path: cfg.Database, RawQuery: "sslmode=disable"}
	tables := []string{"t_ai_tenants", "t_ai_tenant_llms", "tenant_model_provider", "tenant_model_instance", "tenant_model"}
	journal.Event("reserve-schema-before-AutoMigrate", map[string]any{"host": cfg.Host, "port": cfg.Port, "database": cfg.Database, "schema": "public", "tables": tables})
	db, err := gorm.Open(postgres.Open(endpoint.String()), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("owned M SQL connection failed")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	read, err := sql.Open("pgx", endpoint.String())
	if err != nil {
		t.Fatal("independent M SQL connection failed")
	}
	t.Cleanup(func() { read.Close() })
	oldDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = oldDB })
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.TenantLLM{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal("owned M schema migration failed")
	}
	for _, table := range tables {
		var count int
		if err := read.QueryRow("SELECT count(*) FROM " + table).Scan(&count); err != nil || count != 0 {
			t.Fatal("owned M test requires fresh empty tables", table)
		}
	}
	const owner, other, missing = "m-owner", "m-other", "m-missing"
	const builtinName, modernName = "owned-tei", "owned-embedding"
	providerName := "OpenAI-API-Compatible"
	legacyProviderName := "OpenAI"
	var calls atomic.Int64
	var slow atomic.Bool
	entered := make(chan struct{}, 1)
	stopped := make(chan struct{}, 1)
	server := afteraabModelBindingServer(t, journal, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != http.MethodPost {
			t.Error("embedding HTTP method changed")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if r.URL.Path == "/legacy/embeddings" {
			if r.Header.Get("Authorization") != "Bearer private-numeric-legacy-key" || r.Header.Get("api-key") != "" {
				t.Error("numeric binding selected modern credentials")
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			var body struct {
				Model string   `json:"model"`
				Input []string `json:"input"`
			}
			if json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != modernName || !reflect.DeepEqual(body.Input, []string{"owned input"}) {
				t.Error("numeric binding changed model or inputs")
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			fmt.Fprint(w, `{"data":[{"index":0,"embedding":[0,1]}]}`)
			return
		}
		if r.URL.Path != "/embed" || r.Header.Get("Authorization") != "" || r.Header.Get("api-key") != "" {
			t.Error("Builtin endpoint or credential isolation failed")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		var body struct {
			Inputs []string `json:"inputs"`
		}
		if json.NewDecoder(r.Body).Decode(&body) != nil || !reflect.DeepEqual(body.Inputs, []string{"owned input"}) {
			t.Error("Builtin input binding changed")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if slow.Load() {
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush()
			entered <- struct{}{}
			<-r.Context().Done()
			stopped <- struct{}{}
			return
		}
		fmt.Fprint(w, "[[0,1]]")
	}))
	t.Setenv("COMPOSE_PROFILES", "postgres,tei-cpu")
	t.Setenv("TEI_MODEL", builtinName)
	t.Setenv("TEI_BASE_URL", server.URL)
	active, inactive, embedding, chat := "1", "0", "embedding", "chat"
	builtinComposite := builtinName + "@Builtin"
	modernComposite := modernName + "@default@" + providerName
	journal.Event("reserve-fixtures-before-INSERT", map[string]any{"tenant_ids": []string{owner, other}, "legacy_bindings": []any{[]string{owner, "Builtin", builtinName}, []string{other, "Builtin", builtinName}, []string{owner, legacyProviderName, "legacy-embedding"}, []string{other, legacyProviderName, "legacy-embedding"}, []string{owner, providerName, modernName}}, "provider_ids": []string{"m-provider-owner", "m-provider-other"}, "instance_ids": []string{"m-instance-owner", "m-instance-other"}, "model_ids": []string{"m-model-owner", "m-model-other", "m-model-other-name", "m-model-foreign-instance"}, "TEI_endpoint": server.URL, "TEI_model": builtinName, "TEI_profile": "tei-cpu", "inputs": []string{"owned input"}})
	create := func(value any) {
		t.Helper()
		if err := db.Create(value).Error; err != nil {
			t.Fatalf("owned M fixture INSERT failed: %T", value)
		}
	}
	create(&entity.Tenant{ID: owner, Status: &active, EmbdID: builtinComposite})
	create(&entity.Tenant{ID: other, Status: &active, EmbdID: builtinComposite})
	builtin := &entity.TenantLLM{TenantID: owner, LLMFactory: "Builtin", LLMName: afteraabModelString(builtinName), ModelType: &embedding, Status: active}
	create(builtin)
	create(&entity.TenantLLM{TenantID: other, LLMFactory: "Builtin", LLMName: afteraabModelString(builtinName), ModelType: &embedding, Status: active})
	for _, tenant := range []string{owner, other} {
		key := "private-legacy-" + tenant
		create(&entity.TenantLLM{TenantID: tenant, LLMFactory: legacyProviderName, LLMName: afteraabModelString("legacy-embedding"), ModelType: &embedding, APIKey: &key, APIBase: &server.URL, Status: active})
	}
	numericBase, numericKey := server.URL+"/legacy", "private-numeric-legacy-key"
	numericBinding := &entity.TenantLLM{TenantID: owner, LLMFactory: providerName, LLMName: afteraabModelString(modernName), ModelType: &embedding, APIKey: &numericKey, APIBase: &numericBase, Status: active}
	create(numericBinding)
	for _, item := range []struct{ tenant, suffix string }{{owner, "owner"}, {other, "other"}} {
		providerID, instanceID := "m-provider-"+item.suffix, "m-instance-"+item.suffix
		create(&entity.TenantModelProvider{ID: providerID, TenantID: item.tenant, ProviderName: providerName})
		extra, err := EncodeProviderInstanceExtra("default", server.URL)
		if err != nil {
			t.Fatal(err)
		}
		create(&entity.TenantModelInstance{ID: instanceID, ProviderID: providerID, InstanceName: "default", APIKey: "private-key-" + item.suffix, Status: "active", Extra: extra})
		create(&entity.TenantModel{ID: "m-model-" + item.suffix, ProviderID: providerID, InstanceID: instanceID, ModelName: modernName, ModelType: int(entity.ModelTypeFromString(embedding)), Status: "active", Extra: `{"max_tokens":0}`})
	}
	create(&entity.TenantModel{ID: "m-model-other-name", ProviderID: "m-provider-other", InstanceID: "m-instance-other", ModelName: "different-model", ModelType: int(entity.ModelTypeFromString(embedding)), Status: "active", Extra: `{"max_tokens":0}`})
	// This row points at another tenant's instance. The DAO must retain both
	// provider and instance conditions instead of selecting solely by name.
	create(&entity.TenantModel{ID: "m-model-foreign-instance", ProviderID: "m-provider-owner", InstanceID: "m-instance-other", ModelName: "foreign-model", ModelType: int(entity.ModelTypeFromString(embedding)), Status: "active", Extra: `{"max_tokens":0}`})
	t.Cleanup(func() {
		journal.Event("cleanup-owned-fixture-rows", map[string]any{"database": cfg.Database, "tables": tables})
		for _, query := range []string{
			"DELETE FROM tenant_model WHERE id IN ('m-model-owner','m-model-other','m-model-other-name','m-model-foreign-instance')",
			"DELETE FROM tenant_model_instance WHERE id IN ('m-instance-owner','m-instance-other')",
			"DELETE FROM tenant_model_provider WHERE id IN ('m-provider-owner','m-provider-other')",
			"DELETE FROM t_ai_tenant_llms WHERE tenant_id IN ('m-owner','m-other')",
			"DELETE FROM t_ai_tenants WHERE id IN ('m-owner','m-other')",
		} {
			if _, err := read.Exec(query); err != nil {
				t.Error("owned M fixture cleanup failed")
			}
		}
		counts, readbackOK := map[string]int{}, true
		for _, table := range tables {
			var count int
			if err := read.QueryRow("SELECT count(*) FROM " + table).Scan(&count); err != nil {
				readbackOK = false
				t.Error("owned M fixture cleanup readback failed", table)
				continue
			}
			counts[table] = count
			if count != 0 {
				readbackOK = false
				t.Error("owned M fixture rows survived cleanup", table)
			}
		}
		journal.Event("cleanup-owned-fixture-readback", map[string]any{"database": cfg.Database, "table_counts": counts, "readback_ok": readbackOK})
	})
	var storedName, storedType, storedStatus string
	if err := read.QueryRow("SELECT llm_name,mdl_type,status FROM t_ai_tenant_llms WHERE id=$1 AND tenant_id=$2", builtin.ID, owner).Scan(&storedName, &storedType, &storedStatus); err != nil || storedName != builtinName || storedType != embedding || storedStatus != active {
		t.Fatal("independent SQL Builtin binding readback failed")
	}
	journal.Event("independent-binding-readback", map[string]any{"tenant": owner, "numeric_binding_id": builtin.ID, "name": storedName, "capability": storedType, "status": storedStatus})
	catalog := &models.ProviderManager{Providers: []models.Provider{
		{Name: providerName, URL: map[string]string{"default": server.URL}, URLSuffix: models.URLSuffix{Embedding: "embeddings"}},
		{Name: legacyProviderName, URL: map[string]string{"default": server.URL}, URLSuffix: models.URLSuffix{Embedding: "embeddings"}},
	}}
	service := NewModelProviderServiceWithCatalog(catalog, nil)
	modernBound, err := service.GetEmbeddingModelWithContext(t.Context(), owner, modernComposite)
	if err != nil || modernBound.APIConfig.Context != t.Context() || modernBound.ModelName == nil || *modernBound.ModelName != modernName || modernBound.APIConfig.APIKey == nil || *modernBound.APIConfig.APIKey != "private-key-owner" {
		t.Fatal("modern SQL binding lost request context or tenant credentials")
	}
	storedModern, err := dao.NewTenantModelDAO().GetModelByProviderIDAndInstanceIDAndModelNameWithContext(t.Context(), "m-provider-owner", "m-instance-owner", modernName)
	if err != nil || storedModern.ID != "m-model-owner" {
		t.Fatal("context DAO did not preserve provider and instance scope")
	}
	for _, selected := range []string{builtinComposite, ""} {
		bound, err := service.GetEmbeddingModelWithContext(t.Context(), owner, selected)
		if err != nil {
			t.Fatal("authorized Builtin model did not bind", err)
		}
		bound.EmbeddingConfig = &models.EmbeddingConfig{Dimension: 0}
		data, err := bound.Embed(t.Context(), []string{"owned input"})
		if err != nil || len(data) != 1 || data[0].Index != 0 || !reflect.DeepEqual(data[0].Embedding, []float64{0, 1}) || bound.APIConfig.Context != t.Context() {
			t.Fatal("bound Builtin embedding/default/context failed", data, err)
		}
	}
	snapshot := func() []string {
		t.Helper()
		var result []string
		for _, table := range tables {
			var digest string
			query := "SELECT md5(COALESCE(string_agg(row_to_json(r)::text, '|' ORDER BY row_to_json(r)::text), '')) FROM " + table + " r"
			if err := read.QueryRow(query).Scan(&digest); err != nil {
				t.Fatal("independent table digest readback failed")
			}
			result = append(result, digest)
		}
		var used int64
		if err := read.QueryRow("SELECT COALESCE(sum(used_tokens),0) FROM t_ai_tenant_llms").Scan(&used); err != nil {
			t.Fatal("independent usage readback failed")
		}
		return append(result, fmt.Sprint(used))
	}
	deny := func(name string, action func() error) {
		t.Helper()
		beforeCalls, beforeRows := calls.Load(), snapshot()
		if err := action(); err == nil {
			t.Fatal("invalid model binding accepted", name)
		}
		if calls.Load() != beforeCalls || !reflect.DeepEqual(beforeRows, snapshot()) {
			t.Fatal("denied binding caused HTTP or SQL side effects", name)
		}
		journal.Event("binding-denied-zero-side-effect-readback", map[string]any{"scenario": name, "HTTP_delta": 0, "table_row_digests_and_usage": beforeRows})
	}
	bind := func(tenant, name string) func() error {
		return func() error { _, err := service.GetEmbeddingModelWithContext(t.Context(), tenant, name); return err }
	}
	update := func(model any, id any, column string, value any) {
		t.Helper()
		if err := db.Model(model).Where("id = ?", id).Update(column, value).Error; err != nil {
			t.Fatal("owned M fixture mutation failed", column)
		}
	}
	// The TEI default can be configured before any local enrollment exists.
	// Keep a different active declaration, including one for another tenant.
	const configuredName = "org/embed @rev"
	t.Setenv("TEI_MODEL", configuredName)
	deny("explicit unbound TEI with different default", bind(owner, configuredName+"@Builtin"))
	update(&entity.Tenant{}, owner, "embd_id", configuredName+"@Builtin")
	beforeRows := snapshot()
	for _, selector := range []string{"", configuredName, configuredName + "@Builtin", configuredName + "@default@Builtin"} {
		bound, err := service.GetEmbeddingModelWithContext(t.Context(), owner, selector)
		if err != nil || bound.APIConfig.RegisteredModelID != "" {
			t.Fatalf("unregistered TEI default did not bind %q: %v", selector, err)
		}
		bound.EmbeddingConfig = &models.EmbeddingConfig{Dimension: 0}
		data, err := bound.Embed(t.Context(), []string{"owned input"})
		if err != nil || len(data) != 1 || !reflect.DeepEqual(data[0].Embedding, []float64{0, 1}) {
			t.Fatal("unregistered TEI embedding changed", err)
		}
	}
	if !reflect.DeepEqual(beforeRows, snapshot()) {
		t.Fatal("TEI lookup must not create a registration")
	}
	deny("unregistered default does not cross tenants", bind(other, configuredName+"@Builtin"))
	deny("unregistered TEI wrong instance", bind(owner, configuredName+"@foreign@Builtin"))
	update(&entity.Tenant{}, owner, "tenant_embd_id", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
	deny("missing registered default blocks fallback", bind(owner, ""))
	deny("stale textual default cannot bypass ID", bind(owner, configuredName+"@Builtin"))
	update(&entity.Tenant{}, owner, "tenant_embd_id", nil)
	update(&entity.Tenant{}, owner, "embd_id", builtinComposite)
	t.Setenv("TEI_MODEL", builtinName)
	journal.Event("unregistered-builtin-independent-readback", map[string]any{"model": configuredName, "accepted_aliases": 4, "registration_created": false})
	// The same provider/name also exists in the modern tables. Numeric IDs
	// remain direct legacy identities; converting to a name would select the
	// modern endpoint and credentials and silently change the embedding space.
	var numericReadback int
	if err := read.QueryRow("SELECT count(*) FROM t_ai_tenant_llms WHERE id=$1 AND tenant_id=$2 AND llm_factory=$3 AND llm_name=$4 AND api_base=$5 AND mdl_type=$6 AND status=$7", numericBinding.ID, owner, providerName, modernName, numericBase, embedding, active).Scan(&numericReadback); err != nil || numericReadback != 1 {
		t.Fatal("numeric collision fixture independent SQL readback failed")
	}
	numericBound, err := service.GetEmbeddingModelByIDWithContext(t.Context(), owner, fmt.Sprint(numericBinding.ID))
	if err != nil || numericBound.APIConfig.Context != t.Context() || numericBound.APIConfig.APIKey == nil || *numericBound.APIConfig.APIKey != numericKey {
		t.Fatal("numeric model binding did not preserve identity/context")
	}
	numericIdentity, err := service.ResolvedEmbeddingIdentityByID(t.Context(), owner, fmt.Sprint(numericBinding.ID))
	if err != nil || numericIdentity.Model != modernName || numericIdentity.Endpoint != numericBase || numericIdentity.Region != "default" {
		t.Fatal("numeric model identity resolved through modern name")
	}
	modernIdentity, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, modernComposite)
	if err != nil || modernIdentity.Endpoint != server.URL || modernIdentity == numericIdentity || *modernBound.APIConfig.APIKey == numericKey {
		t.Fatal("modern composite and numeric legacy identity collided")
	}
	data, err := numericBound.Embed(t.Context(), []string{"owned input"})
	if err != nil || len(data) != 1 || data[0].Index != 0 || !reflect.DeepEqual(data[0].Embedding, []float64{0, 1}) {
		t.Fatal("numeric bound embedding did not reach legacy HTTP endpoint")
	}
	journal.Event("numeric-collision-independent-binding-readback", map[string]any{"tenant": owner, "numeric_binding_id": numericBinding.ID, "model": numericIdentity.Model, "numeric_endpoint": numericIdentity.Endpoint, "modern_endpoint": modernIdentity.Endpoint, "credentials_distinct": true})
	// A numeric tenant default takes precedence over a valid textual Builtin
	// default, preserving the same exact legacy row and embedding space.
	update(&entity.Tenant{}, owner, "tenant_embd_id", fmt.Sprint(numericBinding.ID))
	numericDefault, err := service.GetEmbeddingModelWithContext(t.Context(), owner, "")
	if err != nil || numericDefault.APIConfig.Context != t.Context() || numericDefault.APIConfig.APIKey == nil || *numericDefault.APIConfig.APIKey != numericKey {
		t.Fatal("numeric tenant default fell back to textual model")
	}
	defaultIdentity, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, "")
	if err != nil || defaultIdentity != numericIdentity {
		t.Fatal("numeric tenant default identity changed embedding space")
	}
	defaultData, err := numericDefault.Embed(t.Context(), []string{"owned input"})
	if err != nil || len(defaultData) != 1 || !reflect.DeepEqual(defaultData[0].Embedding, []float64{0, 1}) {
		t.Fatal("numeric tenant default did not reach exact legacy HTTP binding")
	}
	update(&entity.Tenant{}, owner, "tenant_embd_id", nil)
	update(&entity.Tenant{}, other, "tenant_embd_id", fmt.Sprint(numericBinding.ID))
	deny("foreign numeric default cannot textual fallback", bind(other, ""))
	update(&entity.Tenant{}, other, "tenant_embd_id", nil)
	journal.Event("numeric-default-precedence-readback", map[string]any{"tenant": owner, "numeric_binding_id": numericBinding.ID, "textual_default": builtinComposite, "selected_endpoint": defaultIdentity.Endpoint, "foreign_default_denied": true})
	numericDeny := func(tenant string, id int64) func() error {
		return func() error {
			_, err := service.GetEmbeddingModelByIDWithContext(t.Context(), tenant, fmt.Sprint(id))
			return err
		}
	}
	for _, id := range []int64{0, -1, 999999} {
		deny(fmt.Sprintf("invalid numeric ID %d", id), numericDeny(owner, id))
	}
	deny("numeric wrong tenant cannot modern fallback", numericDeny(other, numericBinding.ID))
	update(&entity.TenantLLM{}, numericBinding.ID, "status", inactive)
	deny("numeric disabled cannot modern fallback", numericDeny(owner, numericBinding.ID))
	deny("disabled numeric identity", func() error {
		identity, err := service.ResolvedEmbeddingIdentityByID(t.Context(), owner, fmt.Sprint(numericBinding.ID))
		if identity != (EmbeddingModelIdentity{}) {
			return nil
		}
		return err
	})
	update(&entity.TenantLLM{}, numericBinding.ID, "status", active)
	update(&entity.TenantLLM{}, numericBinding.ID, "mdl_type", chat)
	deny("numeric wrong capability cannot modern fallback", numericDeny(owner, numericBinding.ID))
	update(&entity.TenantLLM{}, numericBinding.ID, "mdl_type", embedding)
	deny("numeric embedding cannot bind chat", func() error {
		_, err := service.GetChatModelByIDWithContext(t.Context(), owner, fmt.Sprint(numericBinding.ID))
		return err
	})
	deny("numeric embedding cannot bind rerank", func() error {
		_, err := service.GetRerankModelByIDWithContext(t.Context(), owner, fmt.Sprint(numericBinding.ID))
		return err
	})
	numericCtx, numericCancel := context.WithCancel(t.Context())
	numericCancelable, err := service.GetEmbeddingModelByIDWithContext(numericCtx, owner, fmt.Sprint(numericBinding.ID))
	if err != nil || numericCancelable.APIConfig.Context != numericCtx {
		t.Fatal("numeric bound model lost request context")
	}
	numericCancel()
	deny("numeric bound context canceled before HTTP", func() error {
		_, err := numericCancelable.Embed(numericCtx, []string{"owned input"})
		if !errors.Is(err, context.Canceled) {
			return nil
		}
		return err
	})
	deny("numeric canceled before SQL", func() error {
		_, err := service.GetEmbeddingModelByIDWithContext(numericCtx, owner, fmt.Sprint(numericBinding.ID))
		if !errors.Is(err, context.Canceled) {
			return nil
		}
		return err
	})
	deny("missing tenant", bind(missing, builtinComposite))
	deny("wrong Builtin instance", bind(owner, builtinName+"@foreign@Builtin"))
	deny("wrong configured model", bind(owner, "other-model@Builtin"))
	deny("wrong Builtin capability", func() error {
		_, err := service.GetRerankModelWithContext(t.Context(), owner, builtinComposite)
		return err
	})
	// An ordinary modern default must bind while active, then become
	// unavailable through the historical non-context API when inactive.
	update(&entity.Tenant{}, owner, "embd_id", modernComposite)
	if bound, err := service.GetEmbeddingModel(owner, ""); err != nil || bound.APIConfig.APIKey == nil || *bound.APIConfig.APIKey != "private-key-owner" {
		t.Fatal("active ordinary model default did not bind")
	}
	update(&entity.Tenant{}, owner, "status", inactive)
	for _, plain := range []struct {
		name string
		call func() error
	}{
		{"embedding", func() error { _, err := service.GetEmbeddingModel(owner, ""); return err }},
		{"rerank", func() error { _, err := service.GetRerankModel(owner, ""); return err }},
		{"chat", func() error { _, err := service.GetChatModel(owner, ""); return err }},
	} {
		deny("inactive tenant plain default "+plain.name, plain.call)
	}
	deny("inactive Builtin tenant", bind(owner, builtinComposite))
	deny("inactive modern tenant", func() error {
		_, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, modernComposite)
		return err
	})
	deny("inactive numeric tenant", numericDeny(owner, numericBinding.ID))
	update(&entity.Tenant{}, owner, "status", active)
	update(&entity.Tenant{}, owner, "embd_id", builtinComposite)
	update(&entity.TenantLLM{}, builtin.ID, "status", inactive)
	deny("disabled Builtin binding", bind(owner, builtinComposite))
	update(&entity.TenantLLM{}, builtin.ID, "status", active)
	update(&entity.TenantLLM{}, builtin.ID, "mdl_type", chat)
	deny("wrong Builtin binding capability", bind(owner, builtinComposite))
	update(&entity.TenantLLM{}, builtin.ID, "mdl_type", embedding)
	t.Setenv("COMPOSE_PROFILES", "not-tei-cpu")
	deny("profile substring cannot enable TEI", bind(owner, builtinComposite))
	t.Setenv("COMPOSE_PROFILES", "postgres,tei-cpu")
	t.Setenv("TEI_BASE_URL", "")
	deny("missing explicit TEI endpoint", bind(owner, builtinComposite))
	t.Setenv("TEI_BASE_URL", server.URL)
	deny("foreign instance row", bind(owner, "foreign-model@default@"+providerName))
	deny("other tenant has no named instance", bind(owner, modernName+"@other@"+providerName))

	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	deny("canceled before bind", func() error {
		_, err := service.GetEmbeddingModelWithContext(ctx, owner, builtinComposite)
		if !errors.Is(err, context.Canceled) {
			return nil
		}
		return err
	})
	deny("canceled context DAO", func() error {
		_, err := dao.NewTenantModelDAO().GetModelByProviderIDAndInstanceIDAndModelNameWithContext(ctx, "m-provider-owner", "m-instance-owner", modernName)
		if !errors.Is(err, context.Canceled) {
			return nil
		}
		return err
	})
	ctx, cancel = context.WithCancel(t.Context())
	bound, err := service.GetEmbeddingModelWithContext(ctx, owner, builtinComposite)
	if err != nil || bound.APIConfig.Context != ctx {
		t.Fatal("request context did not survive SQL binding")
	}
	slow.Store(true)
	done := make(chan error, 1)
	go func() { _, err := bound.Embed(t.Context(), []string{"owned input"}); done <- err }()
	select {
	case <-entered:
		cancel()
	case <-time.After(3 * time.Second):
		cancel()
		t.Fatal("bound provider request did not start")
	}
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatal("bound provider cancellation cause lost", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("bound provider cancellation failed to drain")
	}
	select {
	case <-stopped:
	case <-time.After(3 * time.Second):
		t.Fatal("bound provider response/socket did not close")
	}
	slow.Store(false)

	beforeIdentityHTTP := calls.Load()
	// Resolve a registered ID and a composite selector independently. Sharing
	// a query vector is safe only when both active bindings point to one space.
	t.Run("dataset embedding selection", func(t *testing.T) {
		id := "23456789abcdef0123456789abcdef01"
		update(&entity.TenantModel{}, "m-model-owner", "id", id)
		defer update(&entity.TenantModel{}, id, "id", "m-model-owner")
		kbs := []*entity.Knowledgebase{{TenantID: owner, TenantEmbdID: &id, EmbdID: "stale@name"}, {TenantID: other, EmbdID: modernComposite}}
		for _, retrieval := range []bool{false, true} {
			if got, err := ValidateDatasetEmbeddingModels(t.Context(), kbs, service, retrieval); err != nil || got != "model:"+id {
				t.Fatal("matching registered and composite selections", got, err)
			}
		}
		kbs[0].TenantID = other
		if _, err := ValidateDatasetEmbeddingModels(t.Context(), kbs, service, true); err == nil {
			t.Fatal("foreign registered ID reused")
		}
		kbs[0].TenantID = owner
		update(&entity.TenantModel{}, id, "status", "disabled")
		defer update(&entity.TenantModel{}, id, "status", "active")
		if _, err := ValidateDatasetEmbeddingModels(t.Context(), kbs, service, true); err == nil {
			t.Fatal("disabled registered ID resolved via stale name")
		}
	})
	identity := func(tenant, name string) EmbeddingModelIdentity {
		t.Helper()
		result, err := service.ResolvedEmbeddingIdentity(t.Context(), tenant, name)
		if err != nil {
			t.Fatal("valid identity resolution failed", err)
		}
		return result
	}
	ownerIdentity, otherIdentity := identity(owner, modernComposite), identity(other, modernComposite)
	if ownerIdentity != otherIdentity || ownerIdentity.Model != modernName || ownerIdentity.Endpoint != server.URL || ownerIdentity.Region != "default" {
		t.Fatal("same embedding space differed by tenant credentials", ownerIdentity, otherIdentity)
	}
	if identity(owner, builtinComposite) != identity(other, builtinComposite) {
		t.Fatal("shared Builtin embedding identity differed by tenant")
	}
	for _, tt := range []struct{ region, endpoint string }{{"default", server.URL + "/other"}, {"other-region", server.URL}} {
		extra, err := EncodeProviderInstanceExtra(tt.region, tt.endpoint)
		if err != nil {
			t.Fatal(err)
		}
		update(&entity.TenantModelInstance{}, "m-instance-other", "extra", extra)
		selected := []*entity.Knowledgebase{{TenantID: owner, EmbdID: modernComposite}, {TenantID: other, EmbdID: modernComposite}}
		if _, err := ValidateDatasetEmbeddingModels(t.Context(), selected, service, true); !errors.Is(err, ErrMixedEmbeddingModels) {
			t.Fatal("mismatched dataset endpoints", err)
		}
		if identity(other, modernComposite) == ownerIdentity {
			t.Fatal("different endpoint/region shared embedding identity")
		}
	}
	extra, _ := EncodeProviderInstanceExtra("default", server.URL)
	update(&entity.TenantModelInstance{}, "m-instance-other", "extra", extra)
	if identity(other, "different-model@default@"+providerName) == ownerIdentity {
		t.Fatal("different model shared embedding identity")
	}
	legacyName := "legacy-embedding@" + legacyProviderName
	if identity(owner, legacyName) != identity(other, legacyName) {
		t.Fatal("same legacy embedding identity differed by credentials")
	}
	update(&entity.TenantModel{}, "m-model-owner", "status", "disabled")
	deny("disabled identity model", func() error {
		_, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, modernComposite)
		return err
	})
	update(&entity.TenantModel{}, "m-model-owner", "status", "active")
	update(&entity.TenantModel{}, "m-model-owner", "model_type", int(entity.ModelTypeFromString(chat)))
	deny("wrong identity capability", func() error {
		_, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, modernComposite)
		return err
	})
	update(&entity.TenantModel{}, "m-model-owner", "model_type", int(entity.ModelTypeFromString(embedding)))
	deny("missing identity", func() error {
		_, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, "missing@default@"+providerName)
		return err
	})
	update(&entity.TenantModelInstance{}, "m-instance-owner", "status", "disabled")
	deny("disabled identity instance", func() error {
		_, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, modernComposite)
		return err
	})
	update(&entity.TenantModelInstance{}, "m-instance-owner", "status", "active")
	if calls.Load() != beforeIdentityHTTP {
		t.Fatal("read-only identity resolution contacted provider")
	}
	journal.Event("identity-zero-HTTP-readback", map[string]any{"HTTP_delta": 0, "same_space_across_tenants": true, "different_model_endpoint_region_rejected": true})
	var legacyBindingID int64
	if err := read.QueryRow("SELECT id FROM t_ai_tenant_llms WHERE tenant_id=$1 AND llm_factory=$2 AND llm_name=$3", owner, legacyProviderName, "legacy-embedding").Scan(&legacyBindingID); err != nil {
		t.Fatal("legacy binding independent ID readback failed")
	}
	for _, unsafeEndpoint := range []string{
		strings.Replace(server.URL, "http://", "http://private-user:unsafe-url-secret@", 1),
		server.URL + "?key=unsafe-url-secret", server.URL + "#unsafe-url-secret",
	} {
		update(&entity.TenantLLM{}, legacyBindingID, "api_base", unsafeEndpoint)
		update(&entity.TenantLLM{}, numericBinding.ID, "api_base", unsafeEndpoint)
		deny("unsafe legacy URL identity rejected privately", func() error {
			identity, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, legacyName)
			if identity != (EmbeddingModelIdentity{}) || err != nil && strings.Contains(err.Error(), "unsafe-url-secret") {
				return nil
			}
			return err
		})
		deny("unsafe numeric URL identity rejected privately", func() error {
			identity, err := service.ResolvedEmbeddingIdentityByID(t.Context(), owner, fmt.Sprint(numericBinding.ID))
			if identity != (EmbeddingModelIdentity{}) || err != nil && strings.Contains(err.Error(), "unsafe-url-secret") {
				return nil
			}
			return err
		})
		deny("unsafe numeric URL cannot bind privately", func() error {
			_, err := service.GetEmbeddingModelByIDWithContext(t.Context(), owner, fmt.Sprint(numericBinding.ID))
			if err != nil && strings.Contains(err.Error(), "unsafe-url-secret") {
				return nil
			}
			return err
		})
	}
	update(&entity.TenantLLM{}, legacyBindingID, "api_base", server.URL)
	update(&entity.TenantLLM{}, numericBinding.ID, "api_base", numericBase)
	journal.Event("reserve-closed-own-pool-failure-case", map[string]any{"database": cfg.Database, "independent_read_pool_retained": true})
	if err := pool.Close(); err != nil {
		t.Fatal("owned SQL pool close failed")
	}
	deny("SQL failure cannot fallback Builtin", bind(owner, builtinComposite))
	deny("SQL failure cannot fallback numeric", numericDeny(owner, numericBinding.ID))
	deny("SQL failure cannot fallback identity", func() error {
		_, err := service.ResolvedEmbeddingIdentity(t.Context(), owner, modernComposite)
		return err
	})
}

func afteraabModelString(value string) *string { return &value }

func afteraabModelBindingServer(t *testing.T, journal *testsupport.CaseJournal, handler http.Handler) *httptest.Server {
	t.Helper()
	var listener net.Listener
	var address string
	for attempt := 0; attempt < 30; attempt++ {
		var token [2]byte
		if _, err := rand.Read(token[:]); err != nil {
			t.Fatal(err)
		}
		address = fmt.Sprintf("127.0.0.1:%d", 30000+int(binary.BigEndian.Uint16(token[:]))%20000)
		journal.Event("reserve-model-binding-listener-before-bind", map[string]any{"address": address})
		if connection, err := net.DialTimeout("tcp", address, 100*time.Millisecond); err == nil {
			connection.Close()
			journal.Event("model-binding-listener-borrowed-occupied", map[string]any{"address": address})
			continue
		}
		var err error
		listener, err = net.Listen("tcp", address)
		if err == nil {
			break
		}
		journal.Event("model-binding-listener-bind-failed", map[string]any{"address": address})
	}
	if listener == nil {
		t.Fatal("owned M listener allocation failed")
	}
	server := &httptest.Server{Listener: listener, Config: &http.Server{Handler: handler}}
	journal.Event("model-binding-listener-allocated", map[string]any{"address": address, "endpoint": "http://" + address})
	t.Cleanup(func() {
		server.Close()
		connection, err := net.DialTimeout("tcp", address, 100*time.Millisecond)
		absent := err != nil
		if connection != nil {
			connection.Close()
		}
		journal.Event("model-binding-listener-cleanup-readback", map[string]any{"address": address, "absent": absent})
		if !absent {
			t.Error("owned M listener survived cleanup")
		}
	})
	server.Start()
	return server
}
