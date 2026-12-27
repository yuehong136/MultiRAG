package handler

import (
	"encoding/json"
	"testing"
)

func TestChatResearchOption(t *testing.T) {
	for _, tc := range []struct {
		input string
		want  any
	}{
		{"", nil}, {"null", nil}, {"false", nil}, {"true", true},
		{"0", 0}, {"1", 1}, {"2", 2}, {"3", 3}, {"4", 4},
	} {
		req := ChatCompletionsRequest{Reasoning: json.RawMessage(tc.input)}
		got, err := req.retrievalConfig()
		if err != nil || got["reasoning"] != tc.want {
			t.Errorf("reasoning=%s => %v (%v)", tc.input, got, err)
		}
	}
	for _, input := range []string{"-1", "5", "1.0", "2.5", `"1"`, "[]", "{}"} {
		req := ChatCompletionsRequest{Reasoning: json.RawMessage(input)}
		if _, err := req.retrievalConfig(); err == nil {
			t.Errorf("accepted reasoning=%s", input)
		}
	}
}
