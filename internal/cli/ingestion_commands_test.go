package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"
	"strings"
	"testing"
)

func TestUserIngestionCommandGrammar(t *testing.T) {
	for _, tc := range []struct {
		parse       func(*Parser) (*Command, error)
		valid, kind string
		invalid     []string
	}{
		{(*Parser).parseUserStartIngestion, "START INGESTION 'one' FROM 'kb';", "api_start_ingestion", []string{"START INGESTION '' FROM 'kb'", "START INGESTION 'a b' FROM 'kb'", "START INGESTION 'a' FROM '../kb'", "START INGESTION 'one' FROM 'kb'; tail"}},
		{(*Parser).parseAPIParseDocuments, "DOCUMENTS 'one two' FROM 'kb'", "api_parse_documents", []string{"DOCUMENTS '' FROM 'kb'", "DOCUMENTS 'a a' FROM 'kb'", "DOCUMENTS 'a' FROM 'kb?url'", "DOCUMENTS 'a' FROM '..'", "DOCUMENTS 'a' FROM 'bad%2fkb'", "DOCUMENTS 'a' FROM 'kb'; trailing"}},
		{(*Parser).parseUserStopIngestion, "STOP INGESTION TASKS 'one two';", "api_stop_ingestion", []string{"STOP INGESTION TASKS ''", "STOP INGESTION TASKS 'a a'", "STOP INGESTION 'a'", "STOP INGESTION TASKS 'a'; tail", "STOP INGESTION TASKS '" + strings.Repeat("a", 33) + "'"}},
	} {
		input := tc.valid
		if tc.kind == "api_parse_documents" {
			input = "PARSE " + input
		}
		cmd, err := NewParser(input).Parse(false)
		if err != nil || cmd.Type != tc.kind {
			t.Fatal(tc.kind, err)
		}
		for _, input := range tc.invalid {
			if bad, err := tc.parse(NewParser(input)); err == nil || bad != nil {
				t.Error(input)
			}
		}
	}
}

func TestUserIngestionCommandsHTTP(t *testing.T) {
	start, _ := NewParser("START INGESTION 'one' FROM 'kb';").parseUserStartIngestion()
	parse, _ := NewParser("DOCUMENT 'one two' FROM 'kb';").parseAPIParseDocuments()
	stop, _ := NewParser("STOP INGESTION TASKS 'one two';").parseUserStopIngestion()
	submit := (*MultiRAGClient).APIParseDocumentsCommand
	cancel := (*MultiRAGClient).APIStopIngestionCommand
	for _, tc := range []struct {
		call    func(*MultiRAGClient, *Command) (ResponseIf, error)
		command *Command
		body    string
		ok      bool
	}{
		{(*MultiRAGClient).APIStartIngestionCommand, start, `{"code":0,"data":{"success_count":1}}`, true},
		{submit, parse, `{"retcode":0,"data":{"success_count":2,"token":"private-value"}}`, true},
		{submit, parse, `{"code":0,"data":{"success_count":1}}`, false},
		{submit, parse, `{"code":0,"data":{"success_count":2,"errors":["private-value"]}}`, false},
		{submit, parse, `{"code":0,"data":null}`, false},
		{submit, parse, `{"code":1,"message":"private-value"}`, false},
		{cancel, stop, `{"code":0,"data":[{"id":"one","status":"STOPPING","extra":"private-value"},{"id":"two","status":"STOPPED"}],"message":"private-value"}`, true},
		{cancel, stop, `{"retcode":0,"data":[{"id":"one","status":"STOPPED"},{"id":"two","status":"STOPPED"}]}`, true},
		{cancel, stop, `{"code":0,"data":[{"id":"one","status":"STOPPING"}]}`, false},
		{cancel, stop, `{"code":0,"data":[{"id":"two","status":"STOPPED"},{"id":"one","status":"STOPPED"}]}`, false},
		{cancel, stop, `{"code":0,"data":[{"id":"one","status":"STOPPED"},{"id":"two","status":"FAILED"}]}`, false},
		{cancel, stop, `{"retcode":403,"retmsg":"private-value"}`, false},
	} {
		if _, err := tc.call(NewMultiRAGClient("user"), tc.command); err == nil {
			t.Fatal("missing authentication")
		}
		c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
			method, path := "POST", "/api/v1/datasets/kb/documents/parse"
			expected := map[string][]string{"document_ids": {"one", "two"}}
			if tc.command == start {
				expected["document_ids"] = []string{"one"}
			}
			if tc.command == stop {
				method, path = "PUT", "/api/v1/datasets/ingestion/tasks"
				expected = map[string][]string{"tasks": {"one", "two"}}
			}
			var body map[string][]string
			if r.Method != method || r.URL.Path != path || r.Header.Get("Authorization") != "Bearer owned" || json.NewDecoder(r.Body).Decode(&body) != nil || !reflect.DeepEqual(expected, body) {
				t.Error("invalid ingestion request")
			}
			fmt.Fprint(w, tc.body)
		})
		if tc.command == start {
			c.HTTPClient.APIKey = ""
			c.HTTPClient.LoginToken = "Bearer owned"
		}
		result, err := tc.call(c, tc.command)
		if (err == nil) != tc.ok || (result != nil) != tc.ok || strings.Contains(fmt.Sprint(result, err), "private-value") {
			t.Fatal("incorrect response handling", tc.command.Type)
		}
	}
}
