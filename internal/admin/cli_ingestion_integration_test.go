//go:build integration

package admin

import (
	"bytes"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"multirag/internal/engine"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"gopkg.in/yaml.v3"
	"multirag/internal/cli"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/server"
)

// Verify argument parsing, login, admin dispatch, output and process exit codes.
func TestAdminIngestionCLIExecutable(t *testing.T) {
	binary := os.Getenv("MULTIRAG_GO_ADMIN_CLI_BIN")
	if binary == "" {
		binary = filepath.Join(t.TempDir(), "multirag-cli")
		build := exec.Command("go", "build", "-o", binary, "./cmd/multirag-cli.go")
		build.Dir = filepath.Join("..", "..")
		if out, err := build.CombinedOutput(); err != nil {
			t.Fatalf("build CLI: %v\n%s", err, out)
		}
	}
	f := newAdminFixture(t)
	if err := f.handler.catalog.LoadAllModels(filepath.Join("..", "..", "configs", "all_models.json")); err != nil {
		t.Fatal(err)
	}
	if err := f.db.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, id := range []string{"owned", "other"} {
		if err := f.db.Create(&entity.Tenant{ID: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.db.Create(&entity.UserTenant{ID: "membership", UserID: "admin", TenantID: "owned", Role: "owner", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	for _, provider := range []entity.TenantModelProvider{{ID: "one", TenantID: "owned", ProviderName: "OpenAI"}, {ID: "two", TenantID: "other", ProviderName: "OpenRouter"}} {
		if err := f.db.Create(&provider).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.db.Create(&entity.TenantModelInstance{ID: "instance", ProviderID: "one", InstanceName: "primary"}).Error; err != nil {
		t.Fatal(err)
	}
	data := f.request(t, "GET", "/providers", "", f.client.AdminServerClient.LoginToken, 200)["data"].([]any)
	if len(data) != 1 || data[0].(map[string]any)["name"] != "OpenAI" || data[0].(map[string]any)["has_instance"] != true {
		t.Fatal("configured providers not tenant scoped", data)
	}
	root := t.TempDir()
	t.Chdir(root)
	if err := os.Mkdir("configs", 0700); err != nil {
		t.Fatal(err)
	}
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	write := func(path string, b []byte) {
		t.Helper()
		if err := os.WriteFile(path, b, 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("configs/private.pem", pem.EncodeToMemory(&pem.Block{Type: "RSA PRIVATE KEY", Bytes: x509.MarshalPKCS1PrivateKey(key)}))
	write("configs/public.pem", pem.EncodeToMemory(&pem.Block{Type: "RSA PUBLIC KEY", Bytes: x509.MarshalPKCS1PublicKey(&key.PublicKey)}))
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	path := os.Getenv("MULTIRAG_GO_ADMIN_NATS_CONFIG")
	if err := server.Init(path); err != nil {
		t.Fatal(err)
	}
	cfg := server.GetConfig()
	if cfg.NATS().Host != "127.0.0.1" || cfg.Ingestor().MQType != "nats" {
		t.Fatal("owned loopback NATS required")
	}
	if err := engine.InitMessageQueueEngine(); err != nil {
		t.Fatal(err)
	}
	queue := engine.GetMessageQueueEngine()
	defer queue.Close()
	if err := queue.InitConsumer(common.IngestionTaskSubject); err != nil {
		t.Fatal(err)
	}
	nc, err := nats.Connect(fmt.Sprintf("nats://127.0.0.1:%d", cfg.NATS().Port))
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	stream, err := js.Stream(t.Context(), "MULTIRAG_TASKS")
	if err != nil {
		t.Fatal(err)
	}
	info, err := stream.Info(t.Context())
	if err != nil || info.State.Msgs != 0 {
		t.Fatal("expected empty owned stream", err)
	}
	password := uuid.NewString()
	hash, err := common.HashPassword(password)
	if err != nil {
		t.Fatal(err)
	}
	if err = f.db.Model(&entity.User{}).Where("id = ?", "admin").Update("password", hash).Error; err != nil {
		t.Fatal(err)
	}
	if err = f.db.AutoMigrate(&entity.IngestionTask{}, &entity.IngestionTaskLog{}, &entity.SystemSettings{}, &entity.APIToken{}); err != nil {
		t.Fatal(err)
	}
	if err = f.db.Create(&entity.IngestionTask{ID: "cli-job", UserID: "member", DocumentID: "doc", DatasetID: "kb", Status: "CREATED"}).Error; err != nil {
		t.Fatal(err)
	}
	host := strings.TrimSuffix(strings.TrimPrefix(f.url, "http://"), "/api/v1/admin")
	config := cli.ConfigFile{AdminServer: &cli.ServerConfig{Host: host, UserName: "admin@example.invalid", Password: password, PublicKeyFile: filepath.Join(root, "configs/public.pem")}}
	contents, err := yaml.Marshal(config)
	if err != nil {
		t.Fatal(err)
	}
	write("cli.yaml", contents)
	for _, tc := range []struct {
		text, want string
		code       int
	}{
		{"SHOW CURRENT", "admin", 0},
		{"LIST CONFIGS", "nats", 0},
		{"LIST SERVICES", "nats", 0},
		{"SHOW SERVICE 'nats'", "message_queue", 0},
		{"SHOW SERVICE 0", "quoted service name", 1},
		{"SHOW SERVICE 'unknown'", "404", 1},
		{"SHUTDOWN SERVICE 'nats'", "admin_shutdown_service is not supported", 1},
		{"RESTART SERVICE 'nats'", "admin_restart_service is not supported", 1},
		{"START SERVICE 'nats'", "admin_start_service is not supported", 1},
		{"LIST ENVS", "DOC_ENGINE", 0},
		{"SET VAR g.check 7", "success", 0},
		{"LIST VARS", "g.check", 0},
		{"SHOW VAR g.check", "7", 0},
		{"GRANT ADMIN 'member@example.invalid'", "SUCCESS", 0},
		{"REVOKE ADMIN 'member@example.invalid'", "SUCCESS", 0},
		{"LIST USER 'missing@example.invalid' DATASETS", "404", 1},
		{"LIST USER 'member@example.invalid' DATASETS", "not supported", 1},
		{"LIST USER 'member@example.invalid' AGENTS", "not supported", 1},
		{"LIST USER 'member@example.invalid' CHATS", "not supported", 1},
		{"LIST USER 'member@example.invalid' SEARCHES", "not supported", 1},
		{"LIST USER 'member@example.invalid' MODELS", "not supported", 1},
		{"LIST USER 'member@example.invalid' FILES", "not supported", 1},
		{"LIST USER 'member@example.invalid' PROVIDERS", "not supported", 1},
		{"LIST USER 'member@example.invalid' PROVIDER 'p' INSTANCES", "not supported", 1},
		{"LIST USER 'member@example.invalid' PROVIDER 'p' INSTANCE 'i' MODELS", "not supported", 1},
		{"LIST USER 'member@example.invalid' DEFAULT MODELS", "not supported", 1},
		{"LIST AVAILABLE PROVIDERS", "OpenRouter", 0},
		{"SHOW PROVIDER 'OpenRouter'", "OpenRouter", 0},
		{"LIST PROVIDER 'OpenRouter' MODELS", "google/gemma-4-31b-it", 0},
		{"SHOW PROVIDER 'OpenRouter' MODEL 'google/gemma-4-31b-it'", "google/gemma-4-31b-it", 0},
		{"LIST MODELS", "zzkj-think", 0},
		{"SHOW MODEL 'WiseDiag-Z1 Think'", "zzkj-think", 0},
		{"SHOW MODEL 'org/name'", "HTTP 404", 1},
		{"LIST RESOURCES", "not supported", 1},
		{"CHECK LICENSE", "not supported", 1},
		{"SHOW LICENSE", "not supported", 1},
		{"CREATE USER 'member@example.invalid' KEY", "not supported", 1},
		{"LIST USER 'member@example.invalid' KEYS", "not supported", 1},
		{"DROP USER 'member@example.invalid' KEY 'fixture'", "not supported", 1},
		{"SHOW ROLE 'staff' PERMISSION", "not supported", 1},
		{"ALTER ROLE 'staff' SET DESCRIPTION 'test'", "not supported", 1},
		{"GRANT 'read,write' ON 'docs' TO ROLE 'staff'", "not supported", 1},
		{"REVOKE 'read' ON 'docs' FROM ROLE 'staff'", "not supported", 1},
		{"START SERVICE 0", "quoted service name", 1},
		{"RESTART SERVICE 0", "quoted service name", 1},
		{"SHUTDOWN SERVICE 0", "quoted service name", 1},
		{"MQ PUBLISH 'g-job'", "SUCCESS", 0},
		{"MQ LIST", "g-job", 0},
		{"MQ PULL 1 NOACK", "nack", 0},
		{"MQ PULL 1", "ack", 0},
		{"MQ SHOW", "message_count", 0},
		{"SHOW ROLE 'staff'", "not supported", 1},
		{"LIST USERS", "member@example.invalid", 0},
		{"LIST USERS ACTIVE", "member@example.invalid", 0},
		{"LIST USERS STORAGE TOP 3", "not supported", 1},
		{"LIST USERS QUOTA 0", "not supported", 1},
		{"SHOW USER 'member@example.invalid'", "member@example.invalid", 0},
		{"SHOW TASKS SUMMARY", "Show ingestion tasks summary", 1},
		{"LIST USER 'member+test@example.invalid' LOGS", "not supported", 1},
		{"LIST USER 'member+test@example.invalid' LOGS 30", "not supported", 1},
		{"LIST USER 'member+test@example.invalid' LOGS 0", "positive days", 1},
		{"STATS USER 'member@example.invalid' DAY", "not supported", 1},
		{"STATS USERS TOP 3", "not supported", 1},
		{"STATS SUMMARY", "not supported", 1},
		{"LIST INGESTION TASKS", "cli-job", 0},
		{"REMOVE USER 'member@example.invalid' INGESTION TASKS 'CREATED'", "not supported", 1},
		{"STOP INGESTION TASKS 'cli-job'", "STOPPED", 0},
		{"REMOVE INGESTION TASKS 'cli-job'", "success", 0},
	} {
		cmd := exec.CommandContext(t.Context(), binary, "--admin", "-f", "cli.yaml", "-o", "json", tc.text)
		var stderr bytes.Buffer
		cmd.Stderr = &stderr
		out, err := cmd.Output()
		if cmd.ProcessState == nil {
			t.Fatalf("%s failed to start: %v", tc.text, err)
		}
		matched := bytes.Contains(out, []byte(tc.want))
		if tc.code != 0 {
			matched = matched || strings.Contains(stderr.String(), tc.want)
		}
		if (err != nil) != (tc.code != 0) || cmd.ProcessState.ExitCode() != tc.code || !matched {
			t.Fatalf("%s: exit=%d expected output fragment %q missing=%t", tc.text, cmd.ProcessState.ExitCode(), tc.want, !matched)
		}
		if tc.code != 0 && strings.HasPrefix(tc.text, "SHOW MODEL ") && len(out) != 0 {
			t.Fatal("failed model lookup wrote to stdout")
		}
		t.Logf("%s exit=%d matched=%q", tc.text, tc.code, tc.want)
		switch {
		case tc.text == "LIST MODELS", tc.text == "SHOW MODEL 'WiseDiag-Z1 Think'":
			var rows []struct {
				Name string `json:"name"`
			}
			if err := json.Unmarshal(out, &rows); err != nil {
				t.Fatal(err)
			}
			if tc.text == "LIST MODELS" {
				if len(rows) != len(f.handler.catalog.ListAllModels()) {
					t.Fatalf("incomplete model catalog: %d rows", len(rows))
				}
			} else if len(rows) != 1 || rows[0].Name != "zzkj-think" {
				t.Fatal("model alias did not resolve to its canonical name")
			}
		case strings.HasPrefix(tc.text, "GRANT ADMIN"), strings.HasPrefix(tc.text, "REVOKE ADMIN"):
			var enabled bool
			if err := f.reader.QueryRow("SELECT is_superuser FROM t_ai_users WHERE id='member'").Scan(&enabled); err != nil || enabled != strings.HasPrefix(tc.text, "GRANT") {
				t.Fatal("independent privilege readback", enabled, err)
			}
		case strings.HasPrefix(tc.text, "SET VAR"):
			var value string
			if err := f.reader.QueryRow("SELECT value FROM t_ai_system_settings WHERE name='g.check'").Scan(&value); err != nil || value != "7" {
				t.Fatal("independent setting readback", value, err)
			}
		case strings.HasPrefix(tc.text, "MQ PUBLISH"), strings.HasPrefix(tc.text, "MQ PULL"):
			wantCount := uint64(1)
			if tc.text == "MQ PULL 1" {
				wantCount = 0
			}
			deadline := time.Now().Add(3 * time.Second)
			for {
				info, err = stream.Info(t.Context())
				if err != nil {
					t.Fatal(err)
				}
				if info.State.Msgs == wantCount {
					break
				}
				if time.Now().After(deadline) {
					t.Fatalf("JetStream has %d messages, expected %d", info.State.Msgs, wantCount)
				}
				time.Sleep(10 * time.Millisecond)
			}
			if wantCount == 1 {
				msg, err := stream.GetMsg(t.Context(), info.State.LastSeq)
				if err != nil || msg.Subject != common.IngestionTaskSubject || !strings.Contains(string(msg.Data), "g-job") {
					t.Fatal("independent published task readback", err)
				}
			}
		}
	}
	var n int
	if err := f.reader.QueryRow("SELECT count(*) FROM t_ai_api_tokens").Scan(&n); err != nil || n != 0 {
		t.Fatal("key changes on open source", n, err)
	}
	if err := f.reader.QueryRow("SELECT count(*) FROM ingestion_task WHERE id='cli-job'").Scan(&n); err != nil || n != 0 {
		t.Fatal("process delete readback", n, err)
	}
}
