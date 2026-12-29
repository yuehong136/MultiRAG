package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"testing"
)

func TestCanonicalStoreAndDeletionGrammar(t *testing.T) {
	for input, kind := range map[string]string{
		`CREATE CHUNK STORE FOR DATASET 'a' VECTOR SIZE 2;`: "dev_create_chunk_store",
		`DROP CHUNK STORE FOR DATASET 'a';`:                 "dev_drop_chunk_store",
		`CREATE METADATA STORE;`:                            "dev_create_metadata_store",
		`DROP METADATA STORE;`:                              "dev_drop_metadata_store",
		`INSERT CHUNKS FROM FILE 'owned.json';`:             "dev_insert_chunks_from_file",
		`DELETE METADATA OF DOCUMENT 'd';`:                  "dev_delete_meta",
		`DELETE METADATA OF DOCUMENT 'd' KEYS '["a.b"]';`:   "dev_delete_meta",
	} {
		cmd, err := NewParser(input).Parse(false)
		if err != nil || cmd.Type != kind {
			t.Fatal(input, cmd, err)
		}
	}
	for _, input := range []string{`DELETE METADATA OF DOCUMENT 'd' KEYS '[]';`, `DELETE METADATA OF DOCUMENT 'd' KEYS 'null';`, `DELETE METADATA OF DOCUMENT 'd' KEYS '["a","a"]';`, `DELETE METADATA OF DOCUMENT 'd' KEYS '[""]';`, `DELETE METADATA OF DOCUMENT 'd'; ignored`, `REMOVE ALL CHUNKS FROM DOCUMENT 'd';`, `GET CHUNK 'c' OF DATASET 'a' DOCUMENT 'd';`, `CREATE DATASET TABLE 'a' VECTOR SIZE 2;`, `DROP METADATA TABLE;`} {
		if _, err := NewParser(input).Parse(false); err == nil {
			t.Fatal("invalid/retired syntax accepted", input)
		}
	}
	for _, word := range []string{"STORE", "CHUNK STORE", "IN"} {
		if !isKeyword(NewLexer(word).NextToken().Type) {
			t.Fatal("keyword not classified", word)
		}
	}
}

func TestMetadataDeleteCLIRequiresAcknowledgment(t *testing.T) {
	response := `{"code":0,"data":true}`
	calls := 0
	srv := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if (r.URL.Path != "/api/v1/document/delete_meta" && r.URL.Path != "/api/v1/document/set_meta") || r.Method != "POST" || r.Header.Get("Authorization") != "Bearer owned" {
			t.Fatal(r.URL, r.Header)
		}
		fmt.Fprint(w, response)
	}))
	defer srv.Close()
	address, _ := url.Parse(srv.URL)
	port, _ := strconv.Atoi(address.Port())
	client := NewMultiRAGClient("user")
	client.HTTPClient.Host = address.Hostname()
	client.HTTPClient.Port = port
	client.HTTPClient.APIKey = "owned"
	command, _ := NewParser(`DELETE METADATA OF DOCUMENT 'd' KEYS '["a"]';`).Parse(false)
	if _, err := client.ExecuteUserCommand(command); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{`{}`, `{"code":0}`, `{"code":0,"data":false}`, `{"code":0,"data":null}`, `{"code":0,"retcode":1,"data":true}`, `{"code":500,"data":true}`} {
		response = bad
		if result, err := client.ExecuteUserCommand(command); err == nil || result != nil {
			t.Fatal("false success", bad, result, err)
		}
	}
	set, _ := NewParser(`SET METADATA OF DOCUMENT 'd' TO '{"zero":0}';`).Parse(false)
	response = `{"code":0,"data":true}`
	if _, err := client.ExecuteUserCommand(set); err != nil {
		t.Fatal(err)
	}
	response = `{"code":0,"data":false}`
	if _, err := client.ExecuteUserCommand(set); err == nil {
		t.Fatal("set metadata false success")
	}
	before := calls
	command.Params["keys"] = "[]"
	if _, err := client.ExecuteUserCommand(command); err == nil || calls != before {
		t.Fatal("invalid selection reached HTTP")
	}
}

func TestBedrockInstanceURLDoesNotInventAWSRegion(t *testing.T) {
	command, err := NewParser(`ADD PROVIDER 'Bedrock' INSTANCE 'office' KEY '{"bedrock_region":"us-east-1"}' URL 'http://127.0.0.1:12345';`).Parse(false)
	if err != nil || command.Params["region"] != nil {
		t.Fatal("instance name replaced credential region", command, err)
	}
}

func TestDatasetImportCLIEndpoints(t *testing.T) {
	for _, tc := range []struct{ kind, payload, path string }{
		{"CHUNKS", `{"knowledgebase_id":"kb","chunks":[{"id":"c","kb_id":"kb","doc_id":"doc"}]}`, "/api/v1/tenant/dev_insert_chunks_from_file"},
		{"METADATA", `{"chunks":[{"id":"doc","kb_id":"kb","meta_fields":{"key":"value"}}]}`, "/api/v1/tenant/dev_insert_metadata_from_file"},
	} {
		t.Run(tc.kind, func(t *testing.T) {
			file := filepath.Join(t.TempDir(), "import.json")
			if err := os.WriteFile(file, []byte(tc.payload), 0600); err != nil {
				t.Fatal(err)
			}
			server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if r.Method != "POST" || r.URL.Path != tc.path || r.Header.Get("Authorization") != "Bearer owned" || json.NewDecoder(r.Body).Decode(&body) != nil || body["file_path"] != nil || body["chunks"] == nil {
					t.Errorf("invalid import %v %v", r.URL, body)
				}
				fmt.Fprint(w, `{"code":0,"data":true}`)
			}))
			defer server.Close()
			address, _ := url.Parse(server.URL)
			client := NewMultiRAGClient("user")
			client.HTTPClient.Host = address.Hostname()
			client.HTTPClient.Port, _ = strconv.Atoi(address.Port())
			client.HTTPClient.APIKey = "owned"
			cmd, err := NewParser(fmt.Sprintf("INSERT %s FROM FILE %q;", tc.kind, file)).Parse(false)
			if err != nil {
				t.Fatal(err)
			}
			if _, err = client.ExecuteUserCommand(cmd); err != nil {
				t.Fatal(err)
			}
		})
	}
}
