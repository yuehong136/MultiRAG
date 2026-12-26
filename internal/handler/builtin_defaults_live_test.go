package handler_test

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"reflect"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

// Reuse the opt-in binding fixture. The runner owns the empty loopback
// database and removes it after both the SQL and handler cases return.
func TestBuiltinDefaultHTTPAndSQL(t *testing.T) {
	path := os.Getenv("MULTIRAG_AFTERAAB_M_CONFIG")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned SQL fixture required")
		}
		t.Skip("requires owned SQL fixture")
	}
	var cfg struct {
		Host, User, Password, Database string
		Port                           int
	}
	data, err := os.ReadFile(path)
	if err != nil || json.Unmarshal(data, &cfg) != nil || cfg.Host != "127.0.0.1" || cfg.Port < 1 || cfg.Port > 65535 || cfg.Database != "multirag_go_models_afteraab_m_20261029" {
		t.Fatal("invalid owned binding database")
	}
	journal := testsupport.NewCase(t)
	dsn := url.URL{Scheme: "postgres", User: url.UserPassword(cfg.User, cfg.Password), Host: net.JoinHostPort(cfg.Host, fmt.Sprint(cfg.Port)), Path: cfg.Database, RawQuery: "sslmode=disable"}
	journal.Event("reserve-binding-schema", map[string]any{"host": dsn.Host, "database": cfg.Database, "tenant": "tei-owner"})
	db, err := gorm.Open(postgres.Open(dsn.String()), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("failed to open private database")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	reader, err := sql.Open("pgx", dsn.String())
	if err != nil {
		t.Fatal("failed to open readback")
	}
	defer reader.Close()
	previous := dao.DB
	dao.DB = db
	defer func() { dao.DB = previous }()
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.TenantLLM{}, &entity.TenantModel{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}); err != nil {
		t.Fatal(err)
	}
	const owner, name = "tei-owner", "org/embed @rev"
	const uri = "/api/v1/models/default"
	active := "1"
	if err := db.Create(&entity.Tenant{ID: owner, Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	defer func() {
		for _, query := range []string{"DELETE FROM t_ai_tenant_llms WHERE tenant_id=$1", "DELETE FROM t_ai_user_tenants WHERE tenant_id=$1", "DELETE FROM t_ai_tenants WHERE id=$1"} {
			if _, err := reader.Exec(query, owner); err != nil {
				t.Error(err)
			}
		}
		for _, table := range []string{"t_ai_tenants", "t_ai_user_tenants", "t_ai_tenant_llms", "tenant_model", "tenant_model_provider", "tenant_model_instance"} {
			var count int
			if err := reader.QueryRow("SELECT count(*) FROM " + table).Scan(&count); err != nil || count != 0 {
				t.Error("private binding fixture not empty", table)
			}
		}
		journal.Event("owned-binding-rows-cleaned", map[string]any{"verified": !t.Failed()})
	}()
	if err := db.Create(&entity.UserTenant{ID: owner, TenantID: owner, UserID: owner, InvitedBy: owner, Role: "owner", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	t.Setenv("COMPOSE_PROFILES", "postgres,tei-cpu")
	t.Setenv("TEI_MODEL", name)
	t.Setenv("TEI_BASE_URL", "http://tei.invalid")
	m := handler.NewTenantHandler(service.NewTenantService(), nil)
	r := gin.New()
	r.Use(func(c *gin.Context) {
		if id := c.GetHeader("X-Fixture"); id != "" {
			c.Set("user", &entity.User{ID: id})
		}
	})
	r.GET(uri, m.GetModels)
	r.PATCH(uri, m.SetModels)
	request := func(user, query string, body any, want common.ErrorCode) map[string]any {
		t.Helper()
		method := http.MethodGet
		if body != nil {
			method = http.MethodPatch
		}
		payload, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		req := httptest.NewRequest(method, uri+query, bytes.NewReader(payload))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Fixture", user)
		w := httptest.NewRecorder()
		r.ServeHTTP(w, req)
		var response map[string]any
		if json.Unmarshal(w.Body.Bytes(), &response) != nil || response["code"] != float64(want) || strings.Contains(w.Body.String(), "tei.invalid") {
			t.Fatalf("unexpected %s response: %s", method, w.Body.String())
		}
		result, _ := response["data"].(map[string]any)
		return result
	}
	assertStored := func(want string) {
		t.Helper()
		var stored string
		var id sql.NullString
		var registrations int
		if err := reader.QueryRow("SELECT embd_id,tenant_embd_id,(SELECT count(*) FROM tenant_model) FROM t_ai_tenants WHERE id=$1", owner).Scan(&stored, &id, &registrations); err != nil || stored != want || id.Valid || registrations != 0 {
			t.Fatalf("unexpected tenant default %q, registered=%t models=%d err=%v", stored, id.Valid, registrations, err)
		}
	}
	selection := map[string]any{"model_type": "embedding", "model_provider": "Builtin", "model_instance": "default", "model_name": name}
	display := []any{map[string]any{"model_type": "embedding", "model_provider": "Builtin", "model_instance": "default", "model_name": name, "enable": true, "model_id": ""}}
	request("", "", selection, common.CodeUnauthorized)
	request("stranger", "", selection, common.CodeDataError)
	request(owner, "?include_builtin=true&include_builtin=false", nil, common.CodeBadRequest)
	if result := request(owner, "?include_builtin=true", nil, common.CodeSuccess); !reflect.DeepEqual(result["builtin_models"], display) {
		t.Fatal("missing public TEI choice", result)
	}
	assertStored("")
	request(owner, "", selection, common.CodeSuccess)
	assertStored(name + "@Builtin")
	if result := request(owner, "", nil, common.CodeSuccess); !reflect.DeepEqual(result, map[string]any{"models": display}) {
		t.Fatal("wrong default display", result)
	}
	for key, invalid := range map[string]string{"model_provider": "foreign", "model_name": "other", "model_instance": "other", "model_type": "chat", "model_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"} {
		cloned := map[string]any{}
		for field, value := range selection {
			cloned[field] = value
		}
		cloned[key] = invalid
		request(owner, "", cloned, common.CodeDataError)
		assertStored(name + "@Builtin")
	}
	for _, invalid := range []string{strings.Repeat("x", 121), "unsafe\nmodel"} {
		t.Setenv("TEI_MODEL", invalid)
		if result := request(owner, "?include_builtin=true", nil, common.CodeSuccess); !reflect.DeepEqual(result["builtin_models"], []any{}) {
			t.Fatal("unwritable default offered", result)
		}
		request(owner, "", map[string]any{"model_type": "embedding", "model_provider": "Builtin", "model_instance": "default", "model_name": invalid}, common.CodeDataError)
		assertStored(name + "@Builtin")
	}
	t.Setenv("TEI_MODEL", name)
	t.Setenv("COMPOSE_PROFILES", "not-tei-cpu")
	request(owner, "", selection, common.CodeDataError)
	assertStored(name + "@Builtin")
	t.Setenv("COMPOSE_PROFILES", "tei-cpu")
	disabledModel, embedding := name, "embedding"
	if err := db.Create(&entity.TenantLLM{TenantID: owner, LLMFactory: "Builtin", LLMName: &disabledModel, ModelType: &embedding, Status: "0"}).Error; err != nil {
		t.Fatal(err)
	}
	request(owner, "", selection, common.CodeDataError)
	if result := request(owner, "?include_builtin=true", nil, common.CodeSuccess); !reflect.DeepEqual(result["builtin_models"], []any{}) {
		t.Fatal("disabled entry offered", result)
	}
	assertStored(name + "@Builtin")
	request(owner, "", map[string]any{"model_type": "embedding", "model_id": ""}, common.CodeSuccess)
	assertStored("")
}
