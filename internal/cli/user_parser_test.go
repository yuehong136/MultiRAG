package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"
	"testing"
)

func TestParseAddModelWithDimensions(t *testing.T) {
	client := batchTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/api/v1/providers/vllm/instances/test/models" {
			t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
		}
		var payload struct {
			Models []map[string]any `json:"models"`
		}
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Error(err)
		}
		want := []map[string]any{
			{"model_name": "a", "model_types": []any{"embedding"}, "max_tokens": float64(0), "max_dimension": float64(2048), "dimensions": []any{float64(64), float64(1024), float64(2048)}},
			{"model_name": "b", "model_types": []any{"embedding"}, "max_tokens": float64(0), "max_dimension": float64(128), "dimensions": []any{}},
			{"model_name": "c", "model_types": []any{"embedding"}, "max_tokens": float64(0)},
			{"model_name": "d", "model_types": []any{"chat", "image2text"}, "max_tokens": float64(1024), "thinking": true},
		}
		if !reflect.DeepEqual(payload.Models, want) {
			t.Errorf("batch payload = %#v, want %#v", payload.Models, want)
		}
		fmt.Fprint(w, `{"code":0}`)
	})
	cmd, err := NewParser(`ADD MODEL 'a b c d' TO PROVIDER 'vllm' INSTANCE 'test' WITH EMBEDDING 2048 64 1024 2048, TOKEN 0 EMBEDDING 128, EMBEDDING, TOKENS 1024 CHAT THINK VISION;`).Parse(false)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := client.ExecuteUserCommand(cmd); err != nil {
		t.Fatal(err)
	}
	for _, options := range []string{"EMBEDDING 128 64.5", "CHAT 64", "EMBEDDING 128 EMBEDDING 64"} {
		if _, err := NewParser("ADD MODEL 'a' TO PROVIDER 'vllm' INSTANCE 'test' WITH " + options + ";").Parse(false); err == nil {
			t.Fatalf("accepted invalid options %q", options)
		}
	}
}
