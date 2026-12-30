package cli

import (
	"encoding/base64"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"testing"
)

func TestCatalogParserAndTransport(t *testing.T) {
	for _, admin := range []bool{false, true} {
		prefix := "api_"
		if admin {
			prefix = "admin_"
		}
		for _, tc := range []struct{ syntax, kind string }{
			{"LIST MODELS;", prefix + "list_all_models"},
			{"SHOW MODEL '组织/a+b?';", prefix + "show_model"},
			{"SHOW PROVIDER 'provider' MODEL 'one';", prefix + "show_provider_model"},
			{"LIST PROVIDER 'provider' MODELS;", prefix + "list_provider_models"},
			{"LIST PROVIDER 'provider' INSTANCE 'instance' MODELS;", prefix + "list_provider_instance_models"},
			{"SHOW PROVIDER 'provider' INSTANCE 'instance' BALANCE;", prefix + "show_provider_instance_balance"},
			{"ALTER PROVIDER 'p' INSTANCE 'i' NAME 'j' KEY '';", prefix + "alter_provider_instance"},
		} {
			cmd, err := NewParser(tc.syntax).Parse(admin)
			if err != nil || cmd.Type != tc.kind {
				t.Fatalf("%q: %v, %v", tc.syntax, cmd, err)
			}
		}
		for _, syntax := range []string{`LIST MODELS FROM 'provider';`, `LIST SUPPORTED MODELS FROM 'p' 'i';`, `SHOW MODEL 'one' FROM 'provider';`, `ALTER INSTANCE 'i' NAME 'j' FROM PROVIDER 'p';`, `ALTER PROVIDER 'p' INSTANCE 'i' KEY 'a' KEY 'b';`, `LIST MODELS`, `LIST MODELS; trailing`, `LIST MODELS;;`, `SHOW MODEL 'one'`, `SHOW MODEL 'one'; trailing`, `SHOW MODEL 'one';;`} {
			if admin && !strings.Contains(syntax, ";") {
				continue
			}
			if _, err := NewParser(syntax).Parse(admin); err == nil {
				t.Fatalf("accepted %q", syntax)
			}
		}
	}
	server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.ContentLength != 0 || len(r.TransferEncoding) != 0 || r.Body != http.NoBody {
			t.Error("catalog needs bodyless GET")
		}
		if r.URL.RawQuery != "" && r.URL.RawQuery != "page=1&page_size=2" {
			t.Error("invalid catalog query", r.URL.RawQuery)
		}
		switch r.URL.Path {
		case "/api/v1/admin/all-models", "/api/v1/all-models", "/api/v1/providers/provider/models", "/api/v1/admin/providers/provider/models":
			fmt.Fprint(w, `{"code":0,"data":[{"name":"static","context_length":0}],"total":1}`)
		case "/api/v1/providers/provider/models/legacy", "/api/v1/admin/providers/provider/models/legacy":
			fmt.Fprint(w, `{"code":0,"data":{"name":"legacy"}}`)
		case "/api/v1/all-models/" + base64.StdEncoding.EncodeToString([]byte("组织/a+b?")), "/api/v1/admin/all-models/" + base64.StdEncoding.EncodeToString([]byte("组织/a+b?")):
			fmt.Fprint(w, `{"code":0,"data":{"name":"static","context_length":0}}`)
		default:
			t.Errorf("wrong path %s", r.URL.Path)
			w.WriteHeader(404)
		}
		wantAuth := "Bearer fixture"
		if strings.HasPrefix(r.URL.Path, "/api/v1/admin/") {
			wantAuth = "fixture"
		}
		if r.Header.Get("Authorization") != wantAuth {
			t.Error("missing login identity")
		}
	}))
	u, _ := url.Parse(server.URL)
	port, _ := strconv.Atoi(u.Port())
	for _, mode := range []string{"admin", "user"} {
		client := NewMultiRAGClient(mode)
		app := newTestCLIWithClient(t, client)
		client.HTTPClient.Host = u.Hostname()
		client.HTTPClient.Port = port
		client.HTTPClient.LoginToken = "fixture"
		for _, syntax := range []string{`LIST MODELS;`, `SHOW MODEL '组织/a+b?';`, `LIST PROVIDER 'provider' MODELS;`, `SHOW PROVIDER 'provider' MODEL 'legacy';`} {
			cmd, err := NewParser(syntax).Parse(mode == "admin")
			if err != nil {
				t.Fatal(err)
			}
			result, err := app.ExecuteCommand(cmd)
			if err != nil {
				t.Fatal(err)
			}
			if result == nil {
				t.Fatal("nil response")
			}
			result.SetOutputFormat(OutputFormatJSON)
		}
		cmd, err := NewParser("LIST MODELS;").Parse(mode == "admin")
		if err != nil {
			t.Fatal(err)
		}
		cmd.Params["page"], cmd.Params["page_size"] = 1, 2
		if _, err := app.ExecuteCommand(cmd); err != nil {
			t.Fatal(err)
		}
		for _, retired := range []string{"show_model", "list_all_models", "show_provider_model"} {
			if _, err := app.ExecuteCommand(NewCommand(retired)); err == nil {
				t.Fatalf("retired key %s", retired)
			}
		}
	}
}

func TestCatalogResponseFailures(t *testing.T) {
	for _, mode := range []string{"user", "admin"} {
		for _, tc := range []struct {
			body             string
			status           int
			listOK, detailOK bool
		}{
			{`null`, 200, false, false}, {`{}`, 200, false, false}, {`{"message":"failure"}`, 200, false, false},
			{`{"code":null,"data":[]}`, 200, false, false}, {`{"code":0}`, 200, false, false},
			{`{"code":0,"data":null}`, 200, false, false}, {`{"code":0,"data":[null]}`, 200, false, false},
			{`{"code":0,"data":{}}`, 200, false, false}, {`{"code":0,"data":{"name":42}}`, 200, false, false},
			{`{"code":0,"data":{"name":" "}}`, 200, false, false}, {`{"code":0,"data":[{}]}`, 200, false, false},
			{`{"code":0,"data":[]}`, 200, true, false}, {`{"code":0,"data":{"name":"valid","context_length":0}}`, 200, false, true},
			{`{"code":400,"data":[],"message":"secret-key"}`, 200, false, false},
			{`secret-key`, 500, false, false}, {`{`, 200, false, false},
		} {
			server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(tc.status); fmt.Fprint(w, tc.body) }))
			u, _ := url.Parse(server.URL)
			port, _ := strconv.Atoi(u.Port())
			client := NewMultiRAGClient(mode)
			app := newTestCLIWithClient(t, client)
			client.HTTPClient.Host = u.Hostname()
			client.HTTPClient.Port = port
			client.HTTPClient.LoginToken = "fixture"
			for _, detail := range []bool{false, true} {
				cmd := NewCommand("api_list_all_models")
				if mode == "admin" {
					cmd.Type = "admin_list_all_models"
				}
				want := tc.listOK
				if detail {
					cmd = NewCommand("api_show_model")
					if mode == "admin" {
						cmd.Type = "admin_show_model"
					}
					cmd.Params["model_name"] = "valid"
					want = tc.detailOK
				}
				_, err := app.ExecuteCommand(cmd)
				if (err == nil) != want {
					t.Fatalf("mode %s detail %v body %s: %v", mode, detail, tc.body, err)
				}
				if err != nil && strings.Contains(err.Error(), "secret-key") {
					t.Fatal("response leaked into error")
				}
			}
		}
	}
}
