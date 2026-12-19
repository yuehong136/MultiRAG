package cli

import (
	"fmt"
	"io"
	"multirag/tests/support"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"testing"
)

func TestProviderMutationsAuthenticateAndReturnNilOnFailure(t *testing.T) {
	commands := []string{`CREATE PROVIDER 'VLLM' INSTANCE 'one' URL 'http://localhost:8000/v1';`, `CREATE PROVIDER 'New API' INSTANCE 'one' KEY 'fixture' URL 'https://owned.invalid/v1';`, `ADD PROVIDER 'Xinference';`, `DELETE PROVIDER 'Xinference';`, `ADD PROVIDER 'Xinference' INSTANCE 'one' KEY '' URL 'http://localhost:9997';`, `ADD MODEL 'version' TO PROVIDER 'Replicate' INSTANCE 'one' WITH TOKENS 2048 CHAT;`, `DELETE PROVIDER 'Replicate' INSTANCE 'one' MODELS 'version';`, `DELETE PROVIDER 'Replicate' INSTANCE 'one';`}
	for _, credential := range []string{"api", "login"} {
		for i, syntax := range commands {
			for _, reply := range []struct {
				name, body string
				status     int
				success    bool
			}{{"success", `{"code":0,"message":"ok"}`, 200, true}, {"missing-code", `{"message":"missing"}`, 200, false}, {"business-error", `{"code":403,"message":"denied"}`, 200, false}, {"http-error", `{"code":0}`, 502, false}} {
				t.Run(fmt.Sprintf("%s/%d/%s", credential, i, reply.name), func(t *testing.T) {
					srv := support.RegisteredHTTPServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Header.Get("Authorization") != "Bearer owned-token" {
							t.Error("CLI credential omitted", r.Header.Get("Authorization"))
						}
						w.WriteHeader(reply.status)
						fmt.Fprint(w, reply.body)
					}))
					defer srv.Close()
					u, _ := url.Parse(srv.URL)
					host, port, _ := net.SplitHostPort(u.Host)
					number, _ := strconv.Atoi(port)
					client := NewMultiRAGClient("user")
					client.HTTPClient.Host = host
					client.HTTPClient.Port = number
					if credential == "api" {
						client.HTTPClient.APIKey = "owned-token"
					} else {
						client.HTTPClient.LoginToken = "owned-token"
					}
					cmd, err := NewParser(syntax).Parse(false)
					if err != nil {
						t.Fatal(syntax, err)
					}
					response, err := client.ExecuteUserCommand(cmd)
					if reply.success {
						if err != nil || response == nil {
							t.Fatal(response, err)
						}
						response.SetOutputFormat("json")
					} else if err == nil || response != nil {
						t.Fatal("failure returned a typed nil or fake success", response, err)
					}
				})
			}
		}
	}
}

func TestProviderMutationsRejectMissingCredentialsBeforeHTTP(t *testing.T) {
	calls := 0
	srv := support.RegisteredHTTPServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls++; w.WriteHeader(500) }))
	defer srv.Close()
	u, _ := url.Parse(srv.URL)
	host, port, _ := net.SplitHostPort(u.Host)
	number, _ := strconv.Atoi(port)
	client := NewMultiRAGClient("user")
	client.HTTPClient.Host = host
	client.HTTPClient.Port = number
	for _, syntax := range []string{`CREATE PROVIDER 'VLLM' INSTANCE 'one' URL 'http://localhost:8000/v1';`, `CREATE PROVIDER 'New API' INSTANCE 'one' KEY 'fixture' URL 'https://owned.invalid/v1';`, `ADD PROVIDER 'Xinference';`, `DELETE PROVIDER 'Xinference';`, `ADD PROVIDER 'Xinference' INSTANCE 'one' KEY '' URL 'http://localhost:9997';`, `ADD MODEL 'version' TO PROVIDER 'Replicate' INSTANCE 'one' WITH TOKENS 2048 CHAT;`, `DELETE PROVIDER 'Replicate' INSTANCE 'one' MODELS 'version';`, `DELETE PROVIDER 'Replicate' INSTANCE 'one';`} {
		cmd, err := NewParser(syntax).Parse(false)
		if err != nil {
			t.Fatal(err)
		}
		if result, err := client.ExecuteUserCommand(cmd); err == nil || result != nil {
			t.Fatal(result, err)
		}
	}
	if calls != 0 {
		t.Fatal("missing credentials reached HTTP", calls)
	}
}

func TestProviderAdminCommandsAndRemovedSyntax(t *testing.T) {
	for _, syntax := range []string{"ADD PROVIDER 'p' 'obsolete';", "ADD PROVIDER 'p' INSTANCE 'i' 'obsolete';", "CREATE PROVIDER 'p' INSTANCE 'i' KEY '';", "DROP MODEL 'm' FROM 'p' 'i';", "REMOVE MODEL 'm' FROM PROVIDER 'p' INSTANCE 'i';", "DROP INSTANCE 'i' FROM 'p';", "DELETE PROVIDER 'p'; trailing"} {
		for _, admin := range []bool{true, false} {
			if _, err := NewParser(syntax).Parse(admin); err == nil {
				t.Error("retired provider grammar accepted", syntax, admin)
			}
		}
	}
	for _, tc := range []struct{ input, method, path, body string }{
		{"LIST PROVIDERS;", "GET", "", ""},
		{"ADD PROVIDER 'p';", "POST", "", `{"provider_name":"p"}`},
		{"ADD PROVIDER 'p' INSTANCE 'i';", "POST", "/p/instances", `{"instance_name":"i"}`},
		{"ADD PROVIDER 'p' INSTANCE 'i' MODEL 'm';", "POST", "/p/instances/i/models", `{"model_names":["m"]}`},
		{"DELETE PROVIDER 'p' INSTANCE 'i' MODEL 'm';", "DELETE", "/p/instances/i/models", `{"model_names":["m"]}`},
		{"DELETE PROVIDER 'p' INSTANCE 'i';", "DELETE", "/p/instances", `{"instance_names":["i"]}`},
		{"DELETE PROVIDER 'p';", "DELETE", "", `{"provider_names":["p"]}`},
	} {
		t.Run(tc.input, func(t *testing.T) {
			cmd, err := NewParser(tc.input).Parse(true)
			if err != nil {
				t.Fatal(err)
			}
			client := NewMultiRAGClient("admin")
			app := newTestCLIWithClient(t, client)
			calls := 0
			srv := support.RegisteredHTTPServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				data, _ := io.ReadAll(r.Body)
				if r.Method != tc.method || r.URL.Path != "/api/v1/admin/providers"+tc.path || string(data) != tc.body || r.Header.Get("Authorization") != "local" {
					t.Error("wrong method, path, identity or request body")
				}
				if r.Method == "GET" {
					fmt.Fprint(w, `{"code":0,"data":[]}`)
				} else {
					w.WriteHeader(501)
				}
			}))
			defer srv.Close()
			u, _ := url.Parse(srv.URL)
			client.HTTPClient.Host = u.Hostname()
			client.HTTPClient.Port, _ = strconv.Atoi(u.Port())
			if _, err = app.ExecuteCommand(cmd); err == nil || calls != 0 {
				t.Fatal("admin session required")
			}
			client.HTTPClient.LoginToken = "local"
			if _, err = app.ExecuteCommand(cmd); (err == nil) != (tc.method == "GET") || calls != 1 {
				t.Fatal(err, calls)
			}
		})
	}
}
