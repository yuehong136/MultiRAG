package handler

import (
	"bytes"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/server"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/service"
	"multirag/internal/testsupport/configtest"
)

func TestRegistrationOCRAndTTSDefaults(t *testing.T) {
	configPath := os.Getenv("MULTIRAG_GO_REGISTRATION_CONFIG")
	if configPath == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned SQL fixture required")
		}
		t.Skip("requires owned SQL fixture")
	}
	t.Chdir(filepath.Join("..", ".."))
	if err := common.InitLogger("warn", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := server.Init(configPath); err != nil {
		t.Fatal(err)
	}
	oldSecret := server.GetSecretKey()
	configtest.Override(t, func(v *serverconfig.Settings) { v.Server.SecretKey = "isolated-registration-fixture-signing-key" })
	if err := server.InitVariables(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { server.SetSecretKey(oldSecret) })
	cfg := server.GetConfig().Database()
	if cfg.Driver != "postgres" || cfg.Host != "127.0.0.1" || !strings.HasPrefix(cfg.Database, "multirag_batch_g_") {
		t.Fatal("unowned database")
	}
	if err := dao.InitDB(t.Context(), true); err != nil {
		t.Fatal(err)
	}
	pool, err := dao.DB.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	dsn, err := dao.PostgresDSN(cfg)
	if err != nil {
		t.Fatal(err)
	}
	read, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer read.Close()
	query := read.QueryRow
	exec := func(stmt string) {
		t.Helper()
		if _, err := read.Exec(stmt); err != nil {
			t.Fatal(err)
		}
	}
	snapshot := func() [7]int {
		t.Helper()
		tables := []string{"t_ai_users", "t_ai_tenants", "t_ai_user_tenants", "t_ai_files", "tenant_model_provider", "tenant_model_instance", "tenant_model"}
		var counts [7]int
		for i, name := range tables {
			if err := query("SELECT count(*) FROM " + name).Scan(&counts[i]); err != nil {
				t.Fatal(err)
			}
		}
		return counts
	}

	privatePEM, err := os.ReadFile("configs/private.pem")
	if err != nil {
		t.Fatal(err)
	}
	block, _ := pem.Decode(privatePEM)
	if block == nil {
		t.Fatal("fixture RSA key absent")
	}
	der := block.Bytes
	if x509.IsEncryptedPEMBlock(block) {
		der, err = x509.DecryptPEMBlock(block, []byte("Welcome"))
		if err != nil {
			t.Fatal(err)
		}
	}
	key, err := x509.ParsePKCS1PrivateKey(der)
	if err != nil {
		t.Fatal(err)
	}
	encrypted, err := rsa.EncryptPKCS1v15(rand.Reader, &key.PublicKey, []byte(base64.StdEncoding.EncodeToString([]byte("registration-fixture-password"))))
	if err != nil {
		t.Fatal(err)
	}
	r := gin.New()
	r.POST("/api/v1/users", NewUserHandler(service.NewUserService()).Register)
	register := func(email string) common.ErrorCode {
		t.Helper()
		body, err := json.Marshal(service.RegisterRequest{
			Email: email, Nickname: "fixture", Password: base64.StdEncoding.EncodeToString(encrypted),
		})
		if err != nil {
			t.Fatal(err)
		}
		req := httptest.NewRequest(http.MethodPost, "/api/v1/users", bytes.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		r.ServeHTTP(rec, req)
		var result struct {
			Code    common.ErrorCode
			Message string
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &result); rec.Code != http.StatusOK || err != nil {
			t.Fatalf("registration HTTP=%d decode=%v", rec.Code, err)
		}
		if result.Code != common.CodeSuccess {
			t.Logf("registration code %d: %s", result.Code, result.Message)
		}
		return result.Code
	}
	readDefaults := func(email, tts, ocr string) string {
		t.Helper()
		var id string
		var gotTTS, gotOCR sql.NullString
		err := query("SELECT u.id, t.tts_id, t.ocr_id FROM t_ai_users u JOIN t_ai_tenants t ON t.id=u.id WHERE u.email=$1", email).Scan(&id, &gotTTS, &gotOCR)
		if err != nil || gotTTS.String != tts || gotOCR.String != ocr || gotTTS.Valid != (tts != "") || gotOCR.Valid != (ocr != "") {
			t.Fatalf("SQL readback TTS=%+v OCR=%+v: %v", gotTTS, gotOCR, err)
		}
		return id
	}

	const email = "media-defaults@fixture.invalid"
	const tts = "tts-1@default-tts@OpenAI"
	const ocr = "mistral-ocr-2512@default-ocr@Mistral"
	if code := register(email); code != common.CodeSuccess {
		t.Fatalf("registration failed: %v", code)
	}
	id := readDefaults(email, tts, ocr)
	// A role belongs to the tenant membership. A fresh registration must not
	// require or recreate an obsolete global role on the user table.
	var membershipRole string
	var globalRole bool
	if err := query("SELECT role, EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='t_ai_users' AND column_name='role_id') FROM t_ai_user_tenants WHERE tenant_id=$1 AND user_id=$1", id).Scan(&membershipRole, &globalRole); err != nil || globalRole || membershipRole != "owner" {
		t.Fatalf("registration role = %q, global column = %v, error = %v", membershipRole, globalRole, err)
	}
	var mask int
	if err := query("SELECT m.model_type FROM t_ai_tenants t JOIN tenant_model m ON t.tenant_ocr_id=m.id WHERE t.id=$1 AND t.tenant_tts_id IS NULL", id).Scan(&mask); err != nil || !entity.ModelType(mask).Has(entity.ModelTypeOCR) {
		t.Fatal("OCR registration and catalog-only TTS defaults", mask, err)
	}
	tenants := service.NewTenantService()
	for modelType, want := range map[entity.ModelType]string{entity.ModelTypeTTS: tts, entity.ModelTypeOCR: ocr} {
		got, err := tenants.GetDefaultModelName(t.Context(), id, modelType)
		if err != nil || got != want {
			t.Fatalf("%s default = %q: %v", modelType, got, err)
		}
		name := strings.Split(want, "@")[0]
		_, _, model, active, err := tenants.GetModelInfo(t.Context(), id, want, modelType.String())
		if err != nil || !active || model == nil || *model != name {
			t.Fatalf("%s configured provider instance did not resolve: %v", modelType, err)
		}
	}
	if got, err := tenants.ListTenantDefaultModels(t.Context(), id); err != nil || len(got) != 2 {
		t.Fatalf("default model list returned %d entries: %v", len(got), err)
	}
	before := snapshot()
	if code := register(email); code != common.CodeOperatingError || before != snapshot() {
		t.Fatalf("duplicate registration returned %v or left rows", code)
	}

	exec("ALTER TABLE t_ai_files ADD CONSTRAINT registration_reject_root CHECK (name <> '/') NOT VALID")
	if code := register("late-failure@fixture.invalid"); code != common.CodeServerError || before != snapshot() {
		t.Fatalf("late SQL failure returned %v or left rows", code)
	}
	exec("ALTER TABLE t_ai_files DROP CONSTRAINT registration_reject_root")

	unsetConfig := filepath.Join(t.TempDir(), "no-defaults.yaml")
	if err := os.WriteFile(unsetConfig, []byte("authentication:\n  enable_register: true\nserver:\n  secret_key: isolated-registration-fixture-key\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := server.Init(unsetConfig); err != nil {
		t.Fatal(err)
	}
	const unsetEmail = "unset-media@fixture.invalid"
	if code := register(unsetEmail); code != common.CodeSuccess {
		t.Fatalf("registration without defaults: %v", code)
	}
	id = readDefaults(unsetEmail, "", "")
	if defaults, err := tenants.ListTenantDefaultModelsWithContext(t.Context(), id); err != nil || len(defaults) != 0 {
		t.Fatalf("unexpected defaults for new tenant: %v, %v", defaults, err)
	}
	if _, err := read.Exec("UPDATE t_ai_tenants SET tts_id='', ocr_id='' WHERE id=$1", id); err != nil {
		t.Fatal(err)
	}
	for _, kind := range []entity.ModelType{entity.ModelTypeTTS, entity.ModelTypeOCR} {
		if name, err := tenants.GetDefaultModelName(t.Context(), id, kind); name != "" || err != nil {
			t.Fatalf("legacy empty default returned %q: %v", name, err)
		}
	}
	readDefaults(email, tts, ocr)

	// Existing SQL NULL and empty selectors both mean unset. A single TTS
	// selection must survive a missing OCR default (and vice versa).
	exec("UPDATE t_ai_tenants SET ocr_id=NULL, tenant_ocr_id=NULL WHERE tts_id<>''")
	got, err := tenants.ListTenantDefaultModelsWithContext(t.Context(), readDefaults(email, tts, ""))
	if err != nil || len(got) != 1 || got[0].ModelType != "tts" || !got[0].Enable {
		t.Fatalf("standalone TTS default: %v %v", got, err)
	}
}

func TestTenantAndUserRegistrationDefaults(t *testing.T) {
	db, read, journal := modelIDScratchDB(t)
	models := []any{&entity.User{}, &entity.UserTenant{}, &entity.Tenant{}, &entity.LLM{}, &entity.TenantLangfuse{}}
	if err := db.AutoMigrate(models...); err != nil {
		t.Fatal(err)
	}
	journal.Event("reserve-registration-defaults", map[string]any{"ids": []string{"fresh", "existing"}})
	for _, id := range []string{"fresh", "existing"} {
		for _, row := range []any{
			&entity.User{ID: id, Email: id + "@defaults.invalid", Nickname: id},
			&entity.UserTenant{ID: id, UserID: id, TenantID: id, Role: "owner", InvitedBy: id},
			&entity.Tenant{ID: id},
			&entity.LLM{ID: id, LLMName: id, FID: "supported", ModelType: "chat"},
			&entity.TenantLangfuse{TenantID: id, Host: "https://tracing.invalid"},
		} {
			if err := db.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
	}
	for _, stmt := range []string{
		"UPDATE t_ai_users SET language='Chinese', color_schema='Dark', timezone='UTC' WHERE id='existing'",
		"UPDATE t_ai_user_tenants SET status='0' WHERE id='existing'",
		"UPDATE t_ai_tenants SET status='0',credit=0 WHERE id='existing'",
		"UPDATE t_ai_llms SET status='0' WHERE id='existing'",
	} {
		if _, err := read.Exec(stmt); err != nil {
			t.Fatal(err)
		}
	}
	if err := db.AutoMigrate(models...); err != nil {
		t.Fatal(err)
	}
	for id, want := range map[string]string{
		"fresh":    "English|Bright|UTC+8\tAsia/Shanghai|1|1|1|512",
		"existing": "Chinese|Dark|UTC|0|0|0|0",
	} {
		var got string
		err := read.QueryRow(`SELECT concat_ws('|',u.language,u.color_schema,u.timezone,m.status,t.status,l.status,t.credit)
			FROM t_ai_users u JOIN t_ai_user_tenants m ON m.user_id=u.id JOIN t_ai_tenants t ON t.id=m.tenant_id
			JOIN t_ai_llms l ON l.id=u.id WHERE u.id=$1 AND t.tts_id IS NULL AND t.ocr_id IS NULL`, id).Scan(&got)
		if err != nil || got != want {
			t.Fatal(id, got, err)
		}
	}
}
