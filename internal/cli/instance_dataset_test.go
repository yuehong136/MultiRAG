package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

func TestDatasetFilesAndIngestionTasks(t *testing.T) {
	const id = "0123456789abcdef0123456789abcdef"
	for _, tc := range []struct {
		text   string
		filter any
		files  bool
	}{
		{"LIST DATASET 'team & east' FILES;", id, true},
		{"LIST DATASET '00000000000000000000000000000001' FILES;", id, true},
		{"LIST DATASET 'team & east' INGESTION TASKS;", id, false},
		{"LIST INGESTION TASKS FROM '" + id + "';", id, false},
		{"LIST INGESTION TASKS;", nil, false},
	} {
		t.Run(tc.text, func(t *testing.T) {
			client := NewMultiRAGClient("user")
			client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || r.Header.Get("Authorization") != "Bearer test-credential" {
					t.Error("wrong method or credential")
				}
				switch r.URL.Path {
				case "/api/v1/datasets":
					name := r.URL.Query().Get("keywords")
					if name == "" || !strings.Contains(tc.text, "'"+name+"'") {
						t.Error("name lookup lost")
					}
					fmt.Fprintf(w, `{"code":0,"total_datasets":1,"data":[{"name":%q,"id":"%s"}]}`, name, id)
				case "/api/v1/datasets/" + id + "/documents":
					if !tc.files || r.URL.RawQuery != "" {
						t.Error("unexpected files request")
					}
					fmt.Fprint(w, `{"code":0,"data":{"docs":[{"id":"file"}],"total":1}}`)
				case "/api/v1/datasets/ingestion/tasks":
					var body map[string]any
					if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
						t.Error(err)
					}
					filter, ok := body["dataset_id"]
					if !ok || len(body) != 1 || tc.files || filter != tc.filter {
						t.Error("dataset filter lost")
					}
					fmt.Fprint(w, `{"code":0,"data":[{"id":"task"}]}`)
				default:
					t.Error("unexpected endpoint")
				}
			})
			c := newTestCLIWithClient(t, client)
			result, err := registryCommand(t, c, tc.text)
			if err != nil {
				t.Fatal(err)
			}
			expected := "task"
			if tc.files {
				expected = "file"
			}
			if !strings.Contains(renderUsage(t, result, OutputFormatJSON), expected) {
				t.Error("missing result")
			}
		})
	}
	for _, text := range []string{"LIST FILES OF DATASET 'x';", "LIST INGESTION TASKS FROM '';", "LIST DATASET 'x' INGESTION;", "LIST DATASET 'x' INGESTION TASKS FROM 'another';", "LIST DEFAULT MODELS; extra"} {
		if _, err := NewParser(text).Parse(false); err == nil {
			t.Error("accepted", text)
		}
	}
}

func TestInstanceModelsInstalledAndSupported(t *testing.T) {
	const statement = "LIST PROVIDER 'OpenAI' INSTANCE 'team-east' MODELS"
	for _, mode := range []string{"admin", "user"} {
		t.Run(mode, func(t *testing.T) {
			client := NewMultiRAGClient(mode)
			prefix, auth := "/api/v1", "Bearer test-credential"
			if mode == "admin" {
				prefix += "/admin"
				auth = "admin-session"
			}
			client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || r.Header.Get("Authorization") != auth || r.URL.Path != prefix+"/providers/OpenAI/instances/team-east/models" {
					t.Error("misrouted instance query")
				}
				switch r.URL.RawQuery {
				case "":
					fmt.Fprint(w, `{"code":0,"data":[{"name":"acme/chat-v1","model_id":42}]}`)
				case "supported=true":
					fmt.Fprint(w, `{"code":0,"data":[{"name":"candidate"}]}`)
				default:
					t.Error("bad inventory selector")
				}
			})
			if mode == "admin" {
				client.HTTPClient.LoginToken = auth
				client.HTTPClient.APIKey = ""
			}
			c := newTestCLIWithClient(t, client)
			for suffix, want := range map[string]string{";": "acme/chat-v1", " SYNC;": "candidate"} {
				result, err := registryCommand(t, c, statement+suffix)
				if mode == "admin" && suffix != ";" {
					if err == nil {
						t.Fatal("admin SYNC accepted")
					}
					continue
				}
				if err != nil {
					t.Fatal(err)
				}
				if !strings.Contains(renderUsage(t, result, OutputFormatJSON), want) {
					t.Fatal("wrong model inventory")
				}
			}
		})
	}
}

func TestProviderPythonInventory(t *testing.T) {
	for _, statement := range []string{"LIST PROVIDERS;", "LIST AVAILABLE PROVIDERS;", "LIST PROVIDER 'OpenAI' MODELS;", "LIST PROVIDER 'OpenAI' INSTANCES;", "LIST PROVIDER 'OpenAI' INSTANCE 'team-east' MODELS;", "LIST PROVIDER 'OpenAI' INSTANCE 'team-east' MODELS SYNC;"} {
		t.Run(statement, func(t *testing.T) {
			client := NewMultiRAGClient("user")
			client.HTTPClient = skillTestClient(t, func(w http.ResponseWriter, r *http.Request) {
				q := r.URL.Query()
				if r.Method != "GET" || r.Header.Get("Authorization") != "Bearer test-credential" || strings.Contains(statement, "SYNC") != (q.Get("supported") == "true") || strings.Contains(statement, "AVAILABLE") != (q.Get("available") == "true") {
					t.Error("provider query or auth lost")
				}
				page := 1
				if q.Has("page") {
					if q.Get("page") != "2" || q.Get("page_size") != "1" {
						t.Error("wrong page")
					}
					page = 2
				}
				field := "name"
				if strings.Contains(statement, "SYNC") || strings.HasSuffix(statement, "'OpenAI' MODELS;") {
					field = "model_name"
				}
				fmt.Fprintf(w, `{"code":0,"data":{"items":[{"%s":"row-%d"}],"total":2,"page_size":1,"page":%d}}`, field, page, page)
			})
			result, err := registryCommand(t, newTestCLIWithClient(t, client), statement)
			if err != nil {
				t.Fatal(err)
			}
			rows := result.(*CommonResponse).Data
			if len(rows) != 2 || rows[0]["name"] != "row-1" || rows[1]["name"] != "row-2" {
				t.Fatal("incomplete inventory", rows)
			}
		})
	}
}
