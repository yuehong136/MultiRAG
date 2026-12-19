package cli

import (
	"encoding/json"
	"fmt"
	"multirag/tests/support"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"testing"
)

func createClient(t *testing.T, handler http.HandlerFunc) *MultiRAGClient {
	t.Helper()
	srv := support.RegisteredHTTPServer(t, handler)
	t.Cleanup(srv.Close)
	u, _ := url.Parse(srv.URL)
	host, port, _ := net.SplitHostPort(u.Host)
	c := NewMultiRAGClient("user")
	c.HTTPClient.Host = host
	c.HTTPClient.Port, _ = strconv.Atoi(port)
	c.HTTPClient.APIKey = "owned"
	return c
}

func TestCreateUserResources(t *testing.T) {
	id := strings.Repeat("d", 32)
	types := map[string]string{"agent": "agents", "search": "searches", "memory": "memories", "chat": "chats", "dataset": "datasets"}
	for kind, route := range types {
		t.Run(kind, func(t *testing.T) {
			c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer owned" {
					t.Error("missing authorization")
				}
				switch r.URL.Path {
				case "/api/v1/models/default":
					fmt.Fprintf(w, `{"code":0,"data":{"models":[{"model_type":"embedding","model_id":"%s","enable":true},{"model_type":"chat","model_id":17,"enable":true}]}}`, id)
					return
				case "/api/v1/agents":
					if r.Method == "GET" {
						if r.URL.Query().Get("keywords") != "mapping" || r.URL.Query().Get("canvas_category") != "dataflow_canvas" {
							t.Error("wrong pipeline lookup")
						}
						fmt.Fprintf(w, `{"code":0,"data":{"canvas":[{"id":"%s","title":"mapping"}],"total":1}}`, id)
						return
					}
				}
				if r.Method != "POST" || r.URL.Path != "/api/v1/"+route {
					t.Error(r.Method, r.URL.Path)
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if kind == "agent" {
					if body["title"] != "demo" || body["dsl"] == nil {
						t.Error(body)
					}
				} else if body["name"] != "demo" {
					t.Error(body)
				}
				if kind == "memory" && (body["llm_id"] != "17" || body["embd_id"] != id || body["memory_type"] == nil) {
					t.Error(body)
				}
				if kind == "dataset" && (body["pipeline_id"] != id || body["parse_type"] != float64(2) || body["embedding_model"] != id) {
					t.Error(body)
				}
				if kind == "search" {
					fmt.Fprint(w, `{"code":0,"data":{"search_id":"created"}}`)
					return
				}
				fmt.Fprint(w, `{"code":0,"data":{"id":"created","token":"secret"}}`)
			})
			input := "CREATE " + kind + " 'demo'"
			if kind == "dataset" {
				input += " WITH EMBEDDING '" + id + "' PIPELINE 'mapping'"
			}
			for _, bad := range []string{input + "; ignored", "CREATE " + kind + " '';"} {
				if _, err := NewParser(bad).Parse(false); err == nil {
					t.Fatal(bad)
				}
			}
			cmd, err := NewParser(input + ";").Parse(false)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := c.ExecuteUserCommand(cmd)
			if err != nil {
				t.Fatal(err)
			}
			data := resp.(*CommonDataResponse).Data
			if data["id"] != "created" || data["name"] != "demo" || len(data) != 2 {
				t.Fatal(data)
			}
		})
	}
}

func TestCreateResourceErrors(t *testing.T) {
	for _, response := range []string{`{"code":0,"data":true}`, `{"data":{"id":"x"}}`, `{"code":403,"message":"secret"}`} {
		c := createClient(t, func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, response) })
		for _, s := range []string{"CREATE MEMORY 'one';", "CREATE AGENT 'one';", "CREATE SEARCH 'one';", "CREATE CHAT 'one';"} {
			cmd, err := NewParser(s).Parse(false)
			if err != nil {
				t.Fatal(err)
			}
			if result, err := c.ExecuteUserCommand(cmd); err == nil || result != nil || strings.Contains(err.Error(), "secret") {
				t.Fatal(s, result, err)
			}
		}
	}
}

func TestNewAPIInitialModels(t *testing.T) {
	c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/providers/New API/instances" || r.Method != "POST" {
			t.Error(r.URL.Path)
		}
		var body struct {
			Models []customModelDeclaration `json:"custom_models"`
			IDs    []string                 `json:"model_ids"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.IDs == nil || len(body.Models) != 2 || body.Models[0].Name != "chat" || body.Models[1].MaxTokens != 4096 || body.Models[1].Types[0] != "embedding" {
			t.Error(body, err)
		}
		fmt.Fprint(w, `{"code":0}`)
	})
	base := "CREATE PROVIDER 'New API' INSTANCE 'local' KEY 'fixture' URL 'https://gateway.example/v1' MODEL 'chat embed' WITH TOKENS 8192 CHAT, "
	for _, bad := range []string{"OCR;", "DOC_PARSE;", "EMBEDDING 32;", "ASR THINK;", "TTS; ignored"} {
		if _, err := NewParser(base + bad).Parse(false); err == nil {
			t.Fatal(bad)
		}
	}
	cmd, err := NewParser(base + "TOKENS 4096 EMBEDDING;").Parse(false)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.ExecuteUserCommand(cmd); err != nil {
		t.Fatal(err)
	}
}
