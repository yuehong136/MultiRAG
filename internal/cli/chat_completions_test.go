package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"testing"
)

func TestChatCompletionsGrammar(t *testing.T) {
	for _, input := range []string{"CHAT COMPLETIONS -h", "chat completions --help;"} {
		cmd, err := NewParser(input).Parse(false)
		if err != nil || cmd.Type != "chat completions help" {
			t.Fatal(input, cmd, err)
		}
	}
	for _, input := range []string{"' '", "'q' SESSION 'abc'", "'q' stream yes", "'q' stream false stream true", "'q' temperature 3", "'q' top_p -1", "'q' history_delimiter '|'", "'q' max_tokens 1.2", "'q'; CHAT 'another';", "--help; SELECT 1;"} {
		if _, err := NewParser("CHAT COMPLETIONS " + input).Parse(false); err == nil {
			t.Fatalf("accepted %q", input)
		}
	}
	cmd, err := NewParser("CHAT COMPLETIONS 'q' CHAT_ID 'c' session 's' system 'prompt' history 'user:q1|assistant:a1' history_delimiter '|' stream true temperature 0 max_tokens 0 presence_penalty -0.5 pass_all_history true legacy false;").Parse(false)
	if err != nil {
		t.Fatal(err)
	}
	payload, err := buildChatCompletionsRequestBody(cmd)
	if err != nil {
		t.Fatal(err)
	}
	messages := payload["messages"].([]map[string]any)
	if len(messages) != 4 || messages[0]["content"] != "prompt" || messages[2]["content"] != "a1" || messages[3]["content"] != "q" || payload["session_id"] != "s" || payload["pass_all_history_messages"] != true || payload["legacy"] != false || payload["temperature"] != 0.0 || payload["max_tokens"] != 0 || payload["presence_penalty"] != -0.5 || payload["top_p"] != nil {
		t.Fatal(payload)
	}
	if chunkContent(map[string]any{"content": "old", "content_with_weight": "citations"}) != "citations" {
		t.Fatal("lost citation text")
	}
}

func TestChatCompletionsHTTP(t *testing.T) {
	for _, tc := range []struct {
		flags, reply string
		success      bool
	}{
		{"", `{"code":0,"data":{"answer":"hello","session_id":"s"}}`, true},
		{"", `{"data":{"answer":"hello"}}`, false},
		{"", `{"code":403,"data":false}`, false},
		{" stream true", "data: {\"code\":0,\"data\":{\"answer\":\"he\",\"session_id\":\"s\"}}\n\ndata:{\"code\":0,\"data\":{\"answer\":\"llo\"}}\n\ndata: {\"code\":0,\"data\":true}\n\n", true},
		{" stream true legacy true", "data: {\"code\":0,\"data\":{\"answer\":\"he\"}}\n\ndata: {\"code\":0,\"data\":{\"answer\":\"hello\",\"session_id\":\"s\"}}\n\ndata: {\"code\":0,\"data\":true}\n\n", true},
		{" stream true", "data: {\"code\":0,\"data\":{\"answer\":\"partial\"}}\n", false},
		{" stream true", "data: {\"code\":500,\"data\":{\"answer\":\"partial\"}}\n\ndata: {\"code\":0,\"data\":true}\n", false},
		{" stream true", "data: bad\n", false},
	} {
		srv := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var payload map[string]any
			if r.URL.Path != "/api/v1/chat/completions" || r.Header.Get("Authorization") != "Bearer fixture-login" || json.NewDecoder(r.Body).Decode(&payload) != nil || payload["question"] != "test" || payload["temperature"] != nil || payload["stream"] != (tc.flags != "") {
				t.Errorf("bad request %s %#v", r.URL.Path, payload)
			}
			if tc.flags != "" {
				w.Header().Set("Content-Type", "text/event-stream")
			}
			fmt.Fprint(w, tc.reply)
		}))
		u, _ := url.Parse(srv.URL)
		client := NewMultiRAGClient("user")
		client.HTTPClient.Host = u.Hostname()
		client.HTTPClient.Port, _ = strconv.Atoi(u.Port())
		client.HTTPClient.LoginToken = "fixture-login"
		cmd, err := NewParser("CHAT COMPLETIONS 'test'" + tc.flags + ";").Parse(false)
		if err != nil {
			t.Fatal(err)
		}
		got, err := (&CLI{client: client}).ExecuteUserCommand(cmd)
		srv.Close()
		if tc.success != (err == nil) {
			t.Fatal(tc.flags, tc.reply, err)
		}
		if err == nil {
			data := got.(*ChatCompletionsResponse).Data
			if data.Answer != "hello" || data.SessionID != "s" {
				t.Fatal(data)
			}
		}
	}
}
