package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"
	"strings"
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

func TestParseAddModelOptionErrors(t *testing.T) {
	for _, tc := range []struct {
		names   string
		options string
		want    string
	}{
		{"first second", "CHAT, CHAT TOKEN 0 TOKENS 5;", "duplicate token limit for model second"},
		{"first second", "CHAT THINK, CHAT THINK THINK;", "duplicate THINK for model second"},
		{"first second", "CHAT, VISION CHAT VISION;", "duplicate model capability image2text for model second"},
		{"first second", "CHAT, TOKENS 0;", "model type required for second"},
		{"first second", "CHAT, ;", "model type required for second"},
		{"first second", "CHAT;", "model config count must match model name count"},
		{"first", "CHAT, CHAT;", "too many model configs"},
		{"first", "CHAT", "expected semicolon"},
		{"first", "CHAT; CHAT", "unexpected trailing model option"},
		{"first first", "CHAT, CHAT;", "duplicate model name: first"},
		{" ", "CHAT;", "between 1 and 100 model names required"},
	} {
		t.Run(tc.names+" "+tc.options, func(t *testing.T) {
			input := fmt.Sprintf("ADD MODEL '%s' TO PROVIDER 'vllm' INSTANCE 'test' WITH %s", tc.names, tc.options)
			cmd, err := NewParser(input).Parse(false)
			if err == nil || cmd != nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("parsed %v with error %v, want %q", cmd, err, tc.want)
			}
		})
	}
}

func TestCLIAddModelTokenLimitError(t *testing.T) {
	cli := &CLI{client: &MultiRAGClient{ServerType: "user"}}
	err := cli.execute("ADD MODEL 'first second' TO PROVIDER 'vllm' INSTANCE 'test' WITH CHAT, CHAT TOKEN 0 TOKEN 1;")
	if err == nil || err.Error() != "duplicate token limit for model second" {
		t.Fatalf("got %v, want model-specific token limit error", err)
	}
	err = cli.execute("ADD MODEL 'first' TO PROVIDER 'vllm' INSTANCE 'test' WITH CHAT TOKEN 'private-value';")
	if err == nil || !strings.HasPrefix(err.Error(), "credential command failed") || strings.Contains(err.Error(), "private-value") {
		t.Fatalf("potential credential was not redacted: %v", err)
	}
}
