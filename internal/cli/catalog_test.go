package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"testing"
)

func TestCatalogParserAndTransport(t *testing.T) {
	for _, admin := range []bool{false, true} {
		for _, tc := range []struct{ syntax, kind string }{
			{`LIST MODELS;`, "list_all_models"},
			{`SHOW MODEL '组织/a+b?';`, "show_catalog_model"},
			{`SHOW MODEL 'one' FROM 'provider';`, "show_model"},
			{`LIST MODELS FROM 'provider';`, "list_provider_models"},
			{`LIST MODELS FROM 'provider' 'instance';`, "list_instance_models"},
			{`LIST SUPPORTED MODELS FROM 'provider' 'instance';`, "list_supported_models"},
		} {
			if admin {
				switch tc.kind {
				case "list_all_models":
					tc.kind = "admin_list_all_models"
				case "show_catalog_model":
					tc.kind = "admin_show_model"
				default:
					if _, err := NewParser(tc.syntax).Parse(true); err == nil {
						t.Fatalf("accepted retired admin syntax %s", tc.syntax)
					}
					continue
				}
			}
			cmd, err := NewParser(tc.syntax).Parse(admin)
			if err != nil || cmd.Type != tc.kind {
				t.Fatalf("%q: %v, %v", tc.syntax, cmd, err)
			}
		}
		for _, syntax := range []string{`LIST MODELS`, `LIST MODELS; trailing`, `LIST MODELS;;`, `SHOW MODEL 'one'`, `SHOW MODEL 'one'; trailing`, `SHOW MODEL 'one';;`} {
			if admin && !strings.Contains(syntax, ";") {
				continue
			}
			if _, err := NewParser(syntax).Parse(admin); err == nil {
				t.Fatalf("accepted %q", syntax)
			}
		}
	}
	server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || (r.ContentLength > 0 && r.URL.Path != "/api/v1/admin/all-models") {
			t.Error("catalog needs bodyless GET")
		}
		switch r.URL.Path {
		case "/api/v1/admin/all-models":
			var b map[string]string
			if err := json.NewDecoder(r.Body).Decode(&b); err != nil {
				t.Fatal(err)
			}
			switch b["model_name"] {
			case "":
				fmt.Fprint(w, `{"code":0,"data":[{"name":"catalog"}]}`)
			case "组织/a+b?":
				fmt.Fprint(w, `{"code":0,"data":{"name":"catalog"}}`)
			default:
				t.Error("incorrect model selector")
			}
		case "/api/v1/all-models", "/api/v1/providers/provider/models", "/api/v1/admin/providers/provider/models":
			fmt.Fprint(w, `{"code":0,"data":[{"name":"static","max_tokens":0}],"total":1}`)
		case "/api/v1/providers/provider/models/legacy", "/api/v1/admin/providers/provider/models/legacy":
			fmt.Fprint(w, `{"code":0,"data":{"name":"legacy"}}`)
		case "/api/v1/all-models/detail":
			if r.URL.Query().Get("model_name") != "组织/a+b?" {
				t.Error("corrupted name")
			}
			fmt.Fprint(w, `{"code":0,"data":{"name":"static","max_tokens":0}}`)
		default:
			t.Errorf("wrong path %s", r.URL.Path)
			w.WriteHeader(404)
		}
		if r.Header.Get("Authorization") != "fixture" {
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
		for _, syntax := range []string{`LIST MODELS;`, `SHOW MODEL '组织/a+b?';`, `LIST MODELS FROM 'provider';`, `SHOW MODEL 'legacy' FROM 'provider';`} {
			if mode == "admin" {
				switch syntax {
				case "LIST MODELS FROM 'provider';":
					syntax = "LIST PROVIDER 'provider' MODELS;"
				case "SHOW MODEL 'legacy' FROM 'provider';":
					syntax = "SHOW PROVIDER 'provider' MODEL 'legacy';"
				}
			}
			cmd, err := NewParser(syntax).Parse(mode == "admin")
			if err != nil {
				t.Fatal(err)
			}
			result, err := app.ExecuteCommand(cmd)
			if err != nil {
				t.Fatal(err)
			}
			result.SetOutputFormat(OutputFormatJSON)
			if result == nil {
				t.Fatal("nil response")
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
			{`{"code":0,"data":[]}`, 200, true, false}, {`{"code":0,"data":{"name":"valid","max_tokens":0}}`, 200, false, true},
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
				cmd := NewCommand("list_all_models")
				if mode == "admin" {
					cmd.Type = "admin_list_all_models"
				}
				want := tc.listOK
				if detail {
					cmd = NewCommand("show_catalog_model")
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
