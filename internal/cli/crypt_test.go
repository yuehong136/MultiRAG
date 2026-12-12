package cli

import (
	"bytes"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestEmbeddedPublicKey(t *testing.T) {
	expected, err := os.ReadFile("../../configs/public.pem")
	if err != nil {
		t.Fatal(err)
	}
	t.Chdir(t.TempDir())
	if err := os.Mkdir("configs", 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile("configs/public.pem", []byte("untrusted"), 0600); err != nil {
		t.Fatal(err)
	}
	c := NewMultiRAGClient("user")
	key, err := c.GetPublicKeyPEM()
	if err != nil || !bytes.Equal(expected, key) {
		t.Fatal("default key differs from shipped key")
	}
	if _, err = c.encryptPassword("fixture"); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"configs/public.pem", "missing-sensitive-path"} {
		c.PublicKeyFile = path
		if _, err = c.encryptPassword("fixture"); err == nil || strings.Contains(err.Error(), path) {
			t.Fatal("bad override was ignored or leaked")
		}
	}
}

func TestKeyFlagIsConnectionScoped(t *testing.T) {
	path := registryConfigPath(t)
	if err := os.WriteFile(path, []byte("host: 127.0.0.1:9380\nkey_file: default.pem\nadmin_server:\n  host: 127.0.0.1:9381\n  key_file: admin.pem\napi_servers:\n  named:\n    host: 127.0.0.1:9382\n    key_file: named.pem\n"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, flag := range []string{"-k", "--key"} {
		for _, admin := range []bool{true, false} {
			args := []string{"-f", path, flag, filepath.Join(filepath.Dir(path), "selected.pem")}
			if admin {
				args = append(args, "--admin")
			}
			args = append(args, "skills", "delete-space", "id", "--key", "job")
			parsed, err := ParseConnectionArgs(args)
			if err != nil || parsed.CommandArgs[3] != "--key" || parsed.CommandArgs[4] != "job" {
				t.Fatal("skills key consumed by connection parser")
			}
			c, err := NewCLIWithArgs(parsed)
			if err != nil {
				t.Fatal(err)
			}
			if c.client.PublicKeyFile != args[3] {
				t.Fatal("initial override lost")
			}
			if err := c.selectServer("user", "named"); err != nil || c.client.PublicKeyFile != "named.pem" {
				t.Fatal("named profile key lost")
			}
			if admin {
				if err := c.selectServer("user", "default"); err != nil || c.client.PublicKeyFile != "default.pem" {
					t.Fatal("admin override affected API profile")
				}
			} else if err := c.selectServer("admin", ""); err != nil || c.client.PublicKeyFile != "admin.pem" {
				t.Fatal("API override affected admin profile")
			}
			c.Cleanup()
		}
		for _, args := range [][]string{{flag}, {flag, ""}, {flag, "--admin"}} {
			if _, err := ParseConnectionArgs(args); err == nil {
				t.Fatal("missing key accepted")
			}
		}
	}
}

func TestSetAPIKeyIsValidatedAndIsolated(t *testing.T) {
	httpClient := skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/api/v1/system/tokens" {
			t.Error("wrong validation request")
		}
		if r.Header.Get("Authorization") == "Bearer valid-canary" {
			fmt.Fprint(w, `{"code":0,"data":[{"token":"valid-canary"}]}`)
			return
		}
		fmt.Fprint(w, `{"code":403,"message":"bad-canary"}`)
	})
	client := &MultiRAGClient{HTTPClient: httpClient, ServerType: "user"}
	httpClient.LoginToken = "session"
	for i, syntax := range []string{"SET KEY 'valid-canary';", "SET KEY 'bad-canary';", "UNSET KEY;", "UNSET KEY;"} {
		cmd, err := NewParser(syntax).Parse(false)
		if err != nil || !credentialInput(syntax) {
			t.Fatal("key grammar or history protection")
		}
		result, err := client.ExecuteUserCommand(cmd)
		if (err != nil) != (i%2 == 1) || strings.Contains(fmt.Sprint(result, err), "canary") {
			t.Fatal("key result or redaction failure")
		}
		if (i < 2 && httpClient.APIKey != "valid-canary") || (i >= 2 && httpClient.APIKey != "") || httpClient.LoginToken != "session" {
			t.Fatal("key mutation contaminated session")
		}
		if _, err := NewParser(syntax).Parse(true); err == nil {
			t.Fatal("user key command in admin mode")
		}
	}
	for _, syntax := range []string{"SET TOKEN 'a';", "UNSET TOKEN;", "SET KEY '';", "SET KEY 'a'; trailing", "UNSET KEY;;"} {
		if _, err := NewParser(syntax).Parse(false); err == nil {
			t.Fatal("invalid key syntax accepted")
		}
	}
}

func TestRetiredKeySyntax(t *testing.T) {
	for _, text := range []string{"CREATE MODEL PROVIDER 'p' 'obsolete';", "DROP TOKEN 'old';", "CREATE TOKEN;", "LIST TOKENS;"} {
		for _, admin := range []bool{false, true} {
			if _, err := NewParser(text).Parse(admin); err == nil {
				t.Fatal("retired key grammar accepted")
			}
		}
	}
	if !credentialInput("CREATE USER 'person' 'credential';") {
		t.Fatal("admin password could enter history")
	}
}

func TestRetiredKeyConfigDoesNotSilentlyFallback(t *testing.T) {
	for _, data := range []string{"public_key_file: canary", "api_servers:\n  other:\n    api_token: canary"} {
		if _, err := decodeConnectionConfig([]byte(data)); err == nil || strings.Contains(err.Error(), "canary") {
			t.Fatal("obsolete key option was ignored or disclosed")
		}
	}
}
