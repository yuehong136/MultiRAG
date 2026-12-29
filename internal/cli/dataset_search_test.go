package cli

import (
	"encoding/json"
	"fmt"
	"io"
	"multirag/tests/support"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
)

func TestDatasetSearchRESTContract(t *testing.T) {
	for _, mode := range []string{"normal", "native", "concurrent"} {
		t.Run(mode, func(t *testing.T) {
			var searches atomic.Int32
			server := support.RegisteredHTTPServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer owned-session" {
					t.Error("missing Bearer session")
				}
				switch r.URL.Path {
				case "/api/v1/datasets":
					fmt.Fprint(w, `{"code":0,"total_datasets":2,"data":[{"id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","name":"a"},{"id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","name":"b"}]}`)
				case "/api/v1/datasets/search":
					searches.Add(1)
					var body struct {
						DatasetIDs []string `json:"dataset_ids"`
						KBID       any      `json:"kb_id"`
						Question   string   `json:"question"`
					}
					if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
						t.Error(err)
						return
					}
					if r.Method != http.MethodPost || len(body.DatasetIDs) != 2 || body.DatasetIDs[0] != "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" || body.DatasetIDs[1] != "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" || body.KBID != nil || body.Question != "question" {
						t.Errorf("wrong search payload: %+v", body)
					}
					fmt.Fprint(w, `{"code":0,"data":{"chunks":[{"chunk_id":"chunk","doc_id":"doc","kb_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","content_with_weight":"answer"}]}}`)
				default:
					t.Errorf("obsolete or unknown path: %s", r.URL.Path)
					http.NotFound(w, r)
				}
			}))
			defer server.Close()
			address, _ := url.Parse(server.URL)
			port, _ := strconv.Atoi(address.Port())
			client := NewMultiRAGClient("user")
			app := newTestCLIWithClient(t, client)
			client.HTTPClient.Host = address.Hostname()
			client.HTTPClient.Port = port
			client.HTTPClient.LoginToken = "owned-session"
			cmd := NewCommand("search_on_datasets")
			cmd.Params["datasets"] = "a,b"
			cmd.Params["question"] = "question"
			switch mode {
			case "normal":
				result, err := app.ExecuteCommand(cmd)
				if err != nil {
					t.Fatal(err)
				}
				rows := result.(*CommonResponse).Data
				if len(rows) != 1 || rows[0]["id"] != "chunk" || rows[0]["content"] != "answer" {
					t.Fatal(rows)
				}
			case "native":
				cmd.Params["iterations"] = 3
				result, err := app.ExecuteCommand(cmd)
				if err != nil {
					t.Fatal(err)
				}
				raw := result.(*BenchmarkRawResponse)
				if len(raw.ResponseList) != 3 {
					t.Fatal(raw)
				}
				for _, resp := range raw.ResponseList {
					if !isSuccess(resp, cmd.Type) {
						t.Fatal("benchmark rejected successful response")
					}
				}
			case "concurrent":
				benchmark := NewCommand("benchmark")
				benchmark.Params["concurrency"] = 2
				benchmark.Params["iterations"] = 3
				benchmark.Params["command"] = cmd
				if _, err := app.ExecuteCommand(benchmark); err != nil {
					t.Fatal(err)
				}
			}
			want := map[string]int32{"normal": 1, "native": 3, "concurrent": 6}[mode]
			if searches.Load() != want {
				t.Fatalf("got %d searches, want %d", searches.Load(), want)
			}
		})
	}
}

func TestDatasetSearchRejectsBusinessFailure(t *testing.T) {
	for _, body := range []string{`{"code":403,"message":"denied"}`, `{}`, `{"code":"0"}`, `not json`} {
		t.Run(body, func(t *testing.T) {
			server := support.RegisteredHTTPServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/api/v1/datasets" {
					fmt.Fprint(w, `{"code":0,"total_datasets":1,"data":[{"id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","name":"a"}]}`)
					return
				}
				fmt.Fprint(w, body)
			}))
			defer server.Close()
			address, _ := url.Parse(server.URL)
			port, _ := strconv.Atoi(address.Port())
			client := NewMultiRAGClient("user")
			app := newTestCLIWithClient(t, client)
			client.HTTPClient.Host = address.Hostname()
			client.HTTPClient.Port = port
			cmd := NewCommand("search_on_datasets")
			cmd.Params["datasets"] = "a"
			cmd.Params["question"] = "question"
			if _, err := app.ExecuteCommand(cmd); err == nil {
				t.Fatal("business failure accepted")
			}
			cmd.Params["iterations"] = 2
			result, err := app.ExecuteCommand(cmd)
			if err != nil {
				t.Fatal(err)
			}
			for _, resp := range result.(*BenchmarkRawResponse).ResponseList {
				if isSuccess(resp, cmd.Type) {
					t.Fatal("benchmark counted failed response as success")
				}
			}
		})
	}
}

func TestDatasetSearchSingleIterationBenchmark(t *testing.T) {
	for _, test := range []struct{ body, want string }{
		{`{"code":0,"data":{"chunks":[]}}`, "COMMAND_COUNT: 1, SUCCESS: 1, FAILURE: 0"},
		{`{"code":403,"message":"denied"}`, "COMMAND_COUNT: 1, SUCCESS: 0, FAILURE: 1"},
	} {
		t.Run(test.want, func(t *testing.T) {
			server := support.RegisteredHTTPServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/api/v1/datasets" {
					fmt.Fprint(w, `{"code":0,"total_datasets":1,"data":[{"id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","name":"a"}]}`)
					return
				}
				if r.URL.Path != "/api/v1/datasets/search" {
					t.Error("obsolete search path")
				}
				fmt.Fprint(w, test.body)
			}))
			defer server.Close()
			address, _ := url.Parse(server.URL)
			port, _ := strconv.Atoi(address.Port())
			client := NewMultiRAGClient("user")
			app := newTestCLIWithClient(t, client)
			client.HTTPClient.Host = address.Hostname()
			client.HTTPClient.Port = port
			nested := NewCommand("search_on_datasets")
			nested.Params["datasets"] = "a"
			nested.Params["question"] = "question"
			benchmark := NewCommand("benchmark")
			benchmark.Params["command"] = nested
			benchmark.Params["concurrency"] = 1
			benchmark.Params["iterations"] = 1
			reader, writer, err := os.Pipe()
			if err != nil {
				t.Fatal(err)
			}
			old := os.Stdout
			os.Stdout = writer
			defer func() { os.Stdout = old }()
			_, runErr := app.RunBenchmark(benchmark)
			writer.Close()
			os.Stdout = old
			output, readErr := io.ReadAll(reader)
			reader.Close()
			if runErr != nil || readErr != nil {
				t.Fatal(runErr, readErr)
			}
			if !strings.Contains(string(output), test.want) {
				t.Fatalf("incorrect single-iteration accounting: %s", output)
			}
		})
	}
}
