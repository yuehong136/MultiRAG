//go:build integration

package admin

import (
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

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
		binary = filepath.Join(t.TempDir(), "multirag_cli")
		build := exec.Command("go", "build", "-o", binary, "./cmd/multirag_cli.go")
		build.Dir = filepath.Join("..", "..")
		if out, err := build.CombinedOutput(); err != nil {
			t.Fatalf("build CLI: %v\n%s", err, out)
		}
	}
	f := newAdminFixture(t)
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
	write("server.yaml", []byte("{}\n"))
	if err := server.FromConfigFile("server.yaml"); err != nil {
		t.Fatal(err)
	}
	password := uuid.NewString()
	hash, err := common.HashPassword(password)
	if err != nil {
		t.Fatal(err)
	}
	if err = f.db.Model(&entity.User{}).Where("id = ?", "admin").Update("password", hash).Error; err != nil {
		t.Fatal(err)
	}
	if err = f.db.AutoMigrate(&entity.IngestionTask{}, &entity.IngestionTaskLog{}, &entity.IngestionTasklet{}, &entity.IngestionTaskletLog{}); err != nil {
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
		{"SHOW ROLE 'staff'", "enterprise edition", 1},
		{"LIST USERS", "member@example.invalid", 0},
		{"SHOW USER 'member@example.invalid'", "member@example.invalid", 0},
		{"SHOW TASKS SUMMARY", "Show ingestion tasks summary", 1},
		{"LIST INGESTION TASKS", "cli-job", 0},
		{"REMOVE USER 'member@example.invalid' INGESTION TASKS 'CREATED'", "enterprise edition", 1},
		{"STOP INGESTION TASKS 'cli-job'", "STOPPED", 0},
		{"REMOVE INGESTION TASKS 'cli-job'", "success", 0},
	} {
		cmd := exec.CommandContext(t.Context(), binary, "--admin", "-f", "cli.yaml", "-o", "json", tc.text)
		out, err := cmd.CombinedOutput()
		if (err != nil) != (tc.code != 0) || cmd.ProcessState.ExitCode() != tc.code || !strings.Contains(string(out), tc.want) {
			t.Fatalf("%s: exit=%d expected output fragment %q missing=%t", tc.text, cmd.ProcessState.ExitCode(), tc.want, !strings.Contains(string(out), tc.want))
		}
		t.Logf("%s exit=%d matched=%q", tc.text, tc.code, tc.want)
	}
	var n int
	if err := f.reader.QueryRow("SELECT count(*) FROM ingestion_task WHERE id='cli-job'").Scan(&n); err != nil || n != 0 {
		t.Fatal("process delete readback", n, err)
	}
}
