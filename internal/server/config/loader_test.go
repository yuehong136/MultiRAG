package config

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func input(t *testing.T, data string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "service.yaml")
	if err := os.WriteFile(path, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestSelectionUsesMatchingBackend(t *testing.T) {
	path := input(t, `mysql: {host: sql-one, port: 3306, name: one, user: one, password: private-sql}
postgresql: {host: sql-two, port: 5432, dbname: two, user: two, password: private-pg}
redis: {host: '[::1]:6380', password: private-cache, db: 7}
milvus: {hosts: 'vector:19530', token: private-vector}
es: {hosts: 'https://search:9200', ca_certs: ca, password: private-search}
storage_engine: {type: minio}
minio: {host: 'files:9000', user: private-store, password: private-store}
s3: {endpoint_url: 'https://objects:9443', secret_key: private-key}
oauth: {provider: {client_secret: private-oauth}}
`)
	for _, tc := range []struct{ driver, env, host, db, doc, storage string }{
		{"postgres", "", "sql-two", "two", "milvus", "minio"},
		{"mysql", "mysql", "sql-one", "one", "elasticsearch", "s3"},
		{"postgres", "postgresql", "sql-two", "two", "elasticsearch", "minio"},
	} {
		t.Setenv("DB_TYPE", tc.env)
		t.Setenv("DOC_ENGINE", tc.doc)
		t.Setenv("STORAGE_IMPL", tc.storage)
		cfg, err := Load(path)
		if err != nil {
			t.Fatal(err)
		}
		db := cfg.Database()
		if db.Driver != tc.driver || db.Host != tc.host || db.Database != tc.db || db.Username != tc.db {
			t.Fatal("crossed database settings")
		}
		if redis := cfg.Redis(); redis.Host != "::1" || redis.Port != 6380 || redis.DB != 7 {
			t.Fatal("wrong cache address")
		}
		if cfg.DocEngine().ES.CACerts != "ca" || cfg.DocEngine().Milvus.Token != "private-vector" {
			t.Fatal("incomplete engine parameters")
		}
		if string(cfg.DocEngine().Type) != tc.doc || string(cfg.StorageEngine().Type) != tc.storage {
			t.Fatal("engine override lost")
		}
		rows, err := cfg.Services()
		if err != nil {
			t.Fatal(err)
		}
		data, err := json.Marshal(rows)
		if err != nil || strings.Contains(string(data), "private-") {
			t.Fatal("inventory contains credentials")
		}
		for _, name := range []string{tc.host, tc.doc, tc.storage} {
			if !strings.Contains(string(data), name) {
				t.Fatalf("missing %s", name)
			}
		}
		rows[0]["name"] = "changed"
		rows[0]["extra"].(map[string]any)["test"] = "changed"
		again, _ := cfg.Services()
		reencoded, _ := json.Marshal(again)
		if string(data) != string(reencoded) {
			t.Fatal("inventory changed across reads")
		}
	}
	t.Setenv("DB_TYPE", "mysql")
	if _, err := Load(input(t, "postgresql: {host: pg}")); err == nil {
		t.Fatal("wrong backend credentials reused")
	}
}

func TestIsolatedSectionValues(t *testing.T) {
	path := input(t, `authentication: {password_recovery_origins: ['https://example.test']}
oauth: {entry: {display_name: Login}}
doc_engine: {type: infinity}
infinity: {uri: localhost:23817, mapping_file_name: sample}
minio: {host: files:9000}
log: {compress: false}
clickhouse: {enabled: true, host: ch, port: 9000}
otel: {enabled: true, sample_ratio: 0.5}
smtp: {mail_server: smtp.local}
user_default_llm:
  default_models:
    ocr_model: {name: scan, factory: Demo}
    tts_model: {name: speak, factory: Demo}
`)
	t.Setenv("STORAGE_IMPL", "minio")
	t.Setenv("DOC_ENGINE", "")
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DocEngine().Type != EngineInfinity || cfg.DocEngine().Infinity.MappingFileName != "sample" || cfg.UserDefaultLLM().DefaultModels.OCRModel.Name != "scan" || cfg.UserDefaultLLM().DefaultModels.TTSModel.Name != "speak" || cfg.SMTP().MailServer != "smtp.local" {
		t.Fatal("missing section")
	}
	cfg.StorageEngine().Minio.Host = "changed"
	cfg.DocEngine().Infinity.URI = "changed"
	*cfg.Log().Compress = true
	delete(cfg.OAuth(), "entry")
	cfg.Authentication().PasswordRecoveryOrigins[0] = "changed"
	cfg.Sections()[0] = "changed"
	var retained *Settings
	updated, err := cfg.With(func(v *Settings) { retained = v; v.Server.Port = 12345; v.OAuth["second"] = OAuthConfig{} })
	if err != nil {
		t.Fatal(err)
	}
	retained.StorageEngine.Minio.Host = "changed"
	delete(retained.OAuth, "second")
	if updated.Server().Port != 12345 || len(updated.OAuth()) != 2 || updated.StorageEngine().Minio.Host != "files:9000" {
		t.Fatal("retained startup settings changed snapshot")
	}
	if cfg.Server().Port != 9384 || len(cfg.OAuth()) != 1 || cfg.StorageEngine().Minio.Host != "files:9000" || *cfg.Log().Compress ||
		cfg.Authentication().PasswordRecoveryOrigins[0] != "https://example.test" || cfg.DocEngine().Infinity.URI != "localhost:23817" || cfg.Sections()[0] == "changed" {
		t.Fatal("modified snapshot")
	}
	if _, err := cfg.With(func(v *Settings) { v.Admin.Port = 65536 }); err == nil {
		t.Fatal("accepted invalid startup override")
	}
	other, err := Load(input(t, "{}"))
	if err != nil || other.DocEngine().Infinity != nil || other.ClickHouse().Enabled || other.OTel().Enabled || other.OAuth() != nil {
		t.Fatal("stale settings after reload", err)
	}
}

func TestInvalidSectionsFailClosed(t *testing.T) {
	for _, body := range []string{
		"redis: {host: 'cache:0'}", "redis: {host: 'cache:not-a-port'}", "redis: {host: 'cache:65536'}", "redis: {host: 'user@cache:1234'}",
		"doc_engine: {type: unknown}", "storage_engine: {type: unknown}", "general: {heartbeat_interval: 0}",
		"ingestor: {mq_type: redis}", "multirag: {http_port: 65535}", "admin: {http_port: -5}",
	} {
		if _, err := Load(input(t, body)); err == nil {
			t.Fatalf("accepted %s", body)
		}
	}
	if _, err := Load(filepath.Join(t.TempDir(), "absent.yml")); err == nil {
		t.Fatal("explicit missing path accepted")
	}
	var absent *Snapshot
	if _, err := absent.Services(); err == nil {
		t.Fatal("uninitialized service list")
	}
}

func TestRegistrationOverrideAndLocaleSnapshot(t *testing.T) {
	t.Setenv("LANG", "")
	t.Setenv("LANGUAGE", "")
	path := input(t, "authentication: {enable_register: false}\ngeneral: {language: zh}\n")
	cfg, err := Load(path)
	if err != nil || cfg.EnableRegister() || cfg.Language() != "Chinese" {
		t.Fatal("file settings not applied", err)
	}
	t.Setenv("LANG", "en_GB.UTF-8")
	t.Setenv("ENABLE_REGISTER", "yes")
	next, err := Load(path)
	if err != nil || !next.EnableRegister() || next.Language() != "English" {
		t.Fatal("environment did not override file", err)
	}
	if cfg.EnableRegister() || cfg.Language() != "Chinese" {
		t.Fatal("earlier snapshot changed")
	}
	t.Setenv("ENABLE_REGISTER", "false")
	off, err := Load(input(t, "{}"))
	if err != nil || off.EnableRegister() {
		t.Fatal("false must override true default", err)
	}
	t.Setenv("ENABLE_REGISTER", "garbage")
	if _, err := Load(path); err == nil {
		t.Fatal("accepted invalid registration switch")
	}
	t.Setenv("ENABLE_REGISTER", "true")
	t.Setenv("REGISTER_ENABLED", "0")
	if _, err := Load(path); err == nil || !strings.Contains(err.Error(), "ENABLE_REGISTER") {
		t.Fatal("obsolete setting must request migration")
	}
}

func TestCacheEndpointsAndCompilerPool(t *testing.T) {
	for _, inputValue := range []string{"redis: {host: cache}", "redis: {port: 6379}", "redis: {host: '[cache]:6379'}", "redis: {host: 'cache:6379', db: -1}", "redis: {host: '[::1]'}", "ingestor: {compiler_pool_size: -1}", "ingestor: {compiler_pool_size: 1.5}", "ingestor: {compiler_pool_size: true}"} {
		if _, err := Load(input(t, inputValue)); err == nil {
			t.Fatalf("accepted invalid %s", inputValue)
		}
	}
	for _, address := range []string{"host: '[::1]:6381'", "host: '::1', port: 6381"} {
		path := input(t, "redis: {"+address+"}\ningestor: {compiler_pool_size: 4}\n")
		cfg, err := Load(path)
		if err != nil || cfg.Redis().Host != "::1" || cfg.Redis().Port != 6381 || cfg.Ingestor().CompilerPoolSize != 4 {
			t.Fatal("failed to resolve Redis endpoint and compiler pool", err)
		}
	}
	cfg, err := Load(input(t, "{}"))
	if err != nil || cfg.Ingestor().CompilerPoolSize != 0 {
		t.Fatal("missing pool setting must use the runtime default", err)
	}
}
