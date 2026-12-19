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

func TestAdminVariableGrammarAndMode(t *testing.T) {
	for _, value := range []struct{ input, want string }{{"0", "0"}, {"false", "false"}, {"-1", "-1"}, {"+1", "+1"}, {"1.5", "1.5"}, {"'local host'", "local host"}, {"''", ""}, {`'{"enabled":false}'`, `{"enabled":false}`}} {
		cmd, err := NewParser("SET VAR mail.value " + value.input + ";").Parse(true)
		if err != nil || cmd.Type != "admin_set_variable" || cmd.Params["var_name"] != "mail.value" || cmd.Params["var_value"] != value.want {
			t.Fatalf("%+v: %+v %v", value, cmd, err)
		}
	}
	for _, text := range []string{"LIST VARS;", "SHOW VAR mail.;", "SET VAR mail.value 0;"} {
		cmd, err := NewParser(text).Parse(true)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := NewMultiRAGClient("user").ExecuteUserCommand(cmd); err == nil {
			t.Fatal("user mode accepted admin variable command")
		}
	}
	for _, text := range []string{"SET VAR mail.value 1.2.3;", "SET VAR mail.port;", "SET VAR mail.port 0 extra;", "SET VAR mail.port 0", "SET VAR mail.port -;", "SET VAR mail.port 0; extra;", "SHOW VAR mail extra;", "SHOW VAR mail; extra;", "LIST VARS extra;", "LIST VARS; extra;"} {
		if _, err := NewParser(text).Parse(true); err == nil {
			t.Fatal("malformed grammar accepted", text)
		}
	}
}

func TestAdminVariablesQueryAndAcknowledgement(t *testing.T) {
	for _, tc := range []struct {
		body      string
		wantError bool
	}{{`{"code":0,"data":[]}`, false}, {`{"retcode":0,"data":[]}`, false}, {`{}`, true}, {`{"code":false,"data":[]}`, true}, {`{"code":0,"retcode":1,"data":[]}`, true}, {`{"code":0,"data":null}`, true}, {`{"code":400,"message":"denied"}`, true}} {
		t.Run(tc.body, func(t *testing.T) {
			server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || r.URL.Path != "/api/v1/admin/variables/bWFpbC4=" || r.URL.RawQuery != "" || r.ContentLength > 0 || r.Header.Get("Authorization") != "owned-admin" {
					t.Error("incorrect admin query contract")
				}
				fmt.Fprint(w, tc.body)
			}))
			defer server.Close()
			address, _ := url.Parse(server.URL)
			port, _ := strconv.Atoi(address.Port())
			client := NewMultiRAGClient("admin")
			app := newTestCLIWithClient(t, client)
			client.HTTPClient.Host = address.Hostname()
			client.HTTPClient.Port = port
			client.HTTPClient.LoginToken = "owned-admin"
			cmd, err := NewParser("SHOW VAR mail.;").Parse(true)
			if err != nil {
				t.Fatal(err)
			}
			_, err = app.ExecuteCommand(cmd)
			if (err != nil) != tc.wantError {
				t.Fatalf("error=%v wanted=%v", err, tc.wantError)
			}
		})
	}
}

func TestSettingsUserGrammarAndSecretBoundaries(t *testing.T) {
	for _, syntax := range []string{"SHOW VAR mail.port;", "SET VAR mail.port 0;", "SHOW VAR 'x' extra;", "SHOW BALANCE FROM 'x';", "SHOW INSTANCE 'x';", "SHOW MODEL 'x' FROM 'y';", "UNSET KEY;", "RESET DEFAULT CHAT;"} {
		if _, err := NewParser(syntax).Parse(false); err == nil {
			t.Errorf("accepted obsolete or invalid grammar: %s", syntax)
		}
	}
	if !credentialInput("SET VAR 'mail.password' 'canary';") || !credentialInput("SET VAR mail.password 'canary") {
		t.Fatal("history would expose a setting")
	}
	client := NewMultiRAGClient("user")
	app := newTestCLIWithClient(t, client)
	if _, err := registryCommand(t, app, "LIST VARS;"); err == nil {
		t.Fatal("missing credential accepted")
	}
	client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-credential" || r.URL.RawQuery != "" {
			t.Error("wrong settings authorization")
		}
		switch r.Method + " " + r.URL.Path {
		case "GET /api/v1/system/variables/bWFpbC4=":
			fmt.Fprint(w, `{"retcode":0,"data":[{"name":"mail.password","value":"owned-canary","data_type":"string"}]}`)
		case "PUT /api/v1/system/variables":
			var body map[string]string
			if json.NewDecoder(r.Body).Decode(&body) != nil || body["var_name"] != "mail.password" || body["var_value"] != "owned-canary" {
				t.Error("invalid update request")
			}
			fmt.Fprint(w, `{"retcode":400,"retmsg":"owned-canary"}`)
		case "GET /api/v1/providers/p/instances/i/balance":
			fmt.Fprint(w, `{"code":0,"data":{"error":"owned-canary"}}`)
		default:
			t.Errorf("unexpected request: %s", r.URL.Path)
		}
	})
	result, err := registryCommand(t, app, "SHOW VAR 'mail.';")
	if err != nil || result.(*CommonResponse).Data[0]["value"] != "" {
		t.Fatal("secret not redacted")
	}
	for _, syntax := range []string{"SET VAR 'mail.password' 'owned-canary';", "SHOW PROVIDER 'p' INSTANCE 'i' BALANCE;"} {
		if _, err := registryCommand(t, app, syntax); err == nil || strings.Contains(err.Error(), "owned-canary") {
			t.Fatal("unsafe acknowledgement")
		}
	}
}

func TestResetDefaultModelKeepsCapability(t *testing.T) {
	for symbol, kind := range map[string]string{"CHAT": "chat", "VISION": "image2text", "EMBEDDING": "embedding", "RERANK": "rerank", "ASR": "speech2text", "TTS": "tts", "OCR": "ocr"} {
		command, err := NewParser("RESET DEFAULT " + symbol + " MODEL;").Parse(false)
		if err != nil || command.Type != "api_reset_default_model" || command.Params["model_type"] != kind {
			t.Errorf("bad default %s: %v %v", symbol, command, err)
		}
	}
}
