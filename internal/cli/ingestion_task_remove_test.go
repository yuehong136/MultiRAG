package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"
	"strings"
	"testing"
)

func TestAPIRemoveIngestionTasks(t *testing.T) {
	for _, input := range []string{"REMOVE INGESTION TASKS '';", "REMOVE INGESTION TASKS 'a a';", "REMOVE INGESTION TASKS 'a'; trailing", "REMOVE INGESTION TASKS '" + strings.Repeat("a", 33) + "';"} {
		if cmd, err := NewParser(input).Parse(false); err == nil || cmd != nil {
			t.Error(input, cmd, err)
		}
	}
	cmd, err := NewParser("REMOVE INGESTION TASKS 'one two';").Parse(false)
	if err != nil || cmd.Type != "api_remove_task" {
		t.Fatal(cmd, err)
	}
	if _, err := NewMultiRAGClient("user").ExecuteUserCommand(cmd); err == nil {
		t.Fatal("anonymous removal accepted")
	}
	for _, tc := range []struct {
		body    string
		success bool
	}{
		{`{"code":0,"data":[{"task_id":"one","remove":"success"},{"task_id":"two","remove":"success"}]}`, true},
		{`{"code":0,"data":[{"task_id":"one","remove":"success"}]}`, false},
		{`{"code":0,"data":[{"task_id":"one","remove":"success"},{"task_id":"two","remove":"fail: secret"}]}`, false},
		{`{"code":0,"data":[{"task_id":"other","remove":"success"},{"task_id":"two","remove":"success"}]}`, false},
		{`{"code":403,"message":"secret"}`, false},
	} {
		c := createClient(t, func(w http.ResponseWriter, r *http.Request) {
			var payload map[string][]string
			if r.Method != "DELETE" || r.URL.Path != "/api/v1/datasets/ingestion/tasks" || r.Header.Get("Authorization") != "Bearer owned" || json.NewDecoder(r.Body).Decode(&payload) != nil || !reflect.DeepEqual(payload, map[string][]string{"tasks": {"one", "two"}}) {
				t.Error("invalid removal request")
			}
			fmt.Fprint(w, tc.body)
		})
		result, err := c.ExecuteUserCommand(cmd)
		if (err == nil) != tc.success || (result != nil) != tc.success || err != nil && strings.Contains(err.Error(), "secret") {
			t.Fatal(result, err)
		}
	}
}
