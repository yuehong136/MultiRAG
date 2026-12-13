package cli

import (
	"bytes"
	"context"
	"fmt"
	"mime/multipart"
	"net/http"
	"os"
	"testing"
)

func TestKeyAndSessionTransports(t *testing.T) {
	for _, tc := range []struct{ name, key, session, want string }{
		{"key", "key", "login", "Bearer key"},
		{"session", "", "login", "Bearer login"},
		{"bearer-session", "", "Bearer login", "Bearer login"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != tc.want {
					t.Error("wrong credential or bearer prefix")
				}
				switch r.Method + " " + r.URL.Path {
				case "GET /api/v1/datasets":
				case "POST /api/v1/files":
					if r.FormValue("probe") != "payload" {
						t.Error("multipart content was lost")
					}
				default:
					t.Error("unexpected URL")
				}
				fmt.Fprint(w, `{"code":0,"data":[]}`)
			})
			client.APIKey = tc.key
			client.LoginToken = tc.session
			if _, err := client.Request(http.MethodGet, "/datasets", "api", nil, nil); err != nil {
				t.Fatal(err)
			}
			var body bytes.Buffer
			form := multipart.NewWriter(&body)
			if err := form.WriteField("probe", "payload"); err != nil {
				t.Fatal(err)
			}
			if err := form.Close(); err != nil {
				t.Fatal(err)
			}
			core := skillCoreClient{ctx: context.Background(), client: client}
			if err := core.UploadMultipart("/files", form.FormDataContentType(), &body); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestEndpointOverrideSeparatesCredentials(t *testing.T) {
	path := registryConfigPath(t)
	if err := os.WriteFile(path, []byte("host: localhost:9380\napi_key: example\nkey_file: old.pem\nadmin_server:\n  host: localhost:9381\n  user_name: owner\n  password: example\n  key_file: admin.pem\n"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		options []string
		key     string
	}{
		{nil, ""},
		{[]string{"--admin"}, ""},
		{[]string{"-t", "explicit"}, "explicit"},
	} {
		args, err := ParseConnectionArgs(append(test.options, "-f", path, "-h", "localhost:9321"))
		if err != nil {
			t.Fatal(err)
		}
		c, err := NewCLIWithArgs(args)
		if err != nil {
			t.Fatal(err)
		}
		defer c.Cleanup()
		if c.client.HTTPClient.APIKey != test.key || c.client.PublicKeyFile != "" || args.Password != "" {
			t.Fatal("saved credentials moved to a new server")
		}
		c.client.HTTPClient.LoginToken = "session"
		for name, value := range map[string]string{"host": "other", "port": "9000"} {
			command := NewCommand("meta")
			command.Params["command"], command.Params["args"] = name, []string{value}
			if c.handleMetaCommand(command) == nil {
				t.Fatal("session moved to a new server")
			}
		}
	}
	for _, stmt := range []string{"BENCHMARK 1 1 SET KEY 'x';", "BENCHMARK 1 1 UNSET KEY;"} {
		if _, err := NewParser(stmt).Parse(false); err == nil {
			t.Fatal("key mutation accepted as benchmark")
		}
	}
}
