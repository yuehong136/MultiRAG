package cli

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"testing"
)

func TestParseChatModes(t *testing.T) {
	tests := []struct {
		input    string
		thinking bool
		stream   bool
	}{
		{input: `CHAT "hello";`},
		{input: `THINK CHAT "hello";`, thinking: true},
		{input: `STREAM CHAT "hello";`, stream: true},
		{input: `STREAM THINK CHAT "hello";`, thinking: true, stream: true},
	}
	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			cmd, err := NewParser(tt.input).Parse(false)
			if err != nil {
				t.Fatalf("Parse() error = %v", err)
			}
			if cmd.Type != "api_chat_to_model" || cmd.Params["thinking"] != tt.thinking || cmd.Params["stream"] != tt.stream {
				t.Fatalf("command = %#v", cmd)
			}
		})
	}
}

func TestParseChatModelIdentifierAndReasoningOptions(t *testing.T) {
	tests := []struct {
		input     string
		paramName string
		want      string
	}{
		{input: `THINK CHAT "deepseek-v4-pro@default@deepseek" "hello" WITH EFFORT HIGH;`, paramName: "effort", want: "high"},
		{input: `THINK CHAT "gpt-5.2@default@openai" "hello" WITH VERBOSITY MEDIUM;`, paramName: "verbosity", want: "medium"},
	}
	for _, tt := range tests {
		t.Run(tt.input, func(t *testing.T) {
			cmd, err := NewParser(tt.input).Parse(false)
			if err != nil {
				t.Fatalf("Parse() error = %v", err)
			}
			if cmd.Params["model_name"] == nil || cmd.Params[tt.paramName] != tt.want {
				t.Fatalf("command = %#v", cmd)
			}
		})
	}
}

func TestParseListSupportedModels(t *testing.T) {
	cmd, err := NewParser(`LIST PROVIDER "deepseek" INSTANCE "default" MODELS SYNC;`).Parse(false)
	if err != nil {
		t.Fatalf("Parse() error = %v", err)
	}
	if cmd.Type != "api_list_provider_instance_models_sync" || cmd.Params["provider_name"] != "deepseek" || cmd.Params["instance_name"] != "default" {
		t.Fatalf("command = %#v", cmd)
	}
}

func TestParseCheckProviderConnection(t *testing.T) {
	cmd, err := NewParser(`CHECK INSTANCE "primary" FROM "minimax";`).Parse(false)
	if err != nil {
		t.Fatalf("Parse() error = %v", err)
	}
	if cmd.Type != "check_provider_connection" || cmd.Params["provider_name"] != "minimax" || cmd.Params["instance_name"] != "primary" {
		t.Fatalf("command = %#v", cmd)
	}

	if _, err = NewParser(`CHECK INSTANCE "primary" FROM "minimax"`).Parse(false); err == nil {
		t.Fatal("Parse() error = nil, want missing semicolon error")
	}
}

func TestNonStreamChatUsesThinkingPayload(t *testing.T) {
	var body map[string]interface{}
	server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/chat/to_model" {
			t.Errorf("path = %q", r.URL.Path)
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("decode body: %v", err)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"code":0,"reasoning_content":"reason","answer":"answer","usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}`))
	}))
	defer server.Close()

	serverURL, _ := url.Parse(server.URL)
	port, _ := strconv.Atoi(serverURL.Port())
	client := NewMultiRAGClient("user")
	client.HTTPClient.Host = serverURL.Hostname()
	client.HTTPClient.Port = port

	cmd, err := NewParser(`THINK CHAT "glm-test@default@zhipu-ai" "hello" WITH EFFORT HIGH;`).Parse(false)
	if err != nil {
		t.Fatalf("Parse() error = %v", err)
	}
	response, err := client.ExecuteUserCommand(cmd)
	if err != nil {
		t.Fatalf("ExecuteUserCommand() error = %v", err)
	}
	if body["provider_name"] != "zhipu-ai" || body["instance_name"] != "default" || body["stream"] != false || body["thinking"] != true || body["model_name"] != "glm-test" || body["effort"] != "high" {
		t.Fatalf("body = %#v", body)
	}
	if _, present := body["message"]; present {
		t.Fatal("legacy message still emitted")
	}
	messages, ok := body["messages"].([]interface{})
	if !ok || len(messages) != 1 || messages[0].(map[string]interface{})["content"] != "hello" {
		t.Fatalf("messages %#v", body)
	}
	result, ok := response.(*NonStreamResponse)
	if !ok || result.Answer != "answer" || result.ReasoningContent != "reason" {
		t.Fatalf("response = %#v", response)
	}
	if result.Usage == nil || result.Usage.TotalTokens != 10 || renderUsage(t, result, OutputFormatPlain) != "Thinking: reason\nAnswer: answer\nInput tokens: 7\nOutput tokens: 3\n" {
		t.Fatal("missing model token split", result.Usage)
	}
	if got := renderUsage(t, &NonStreamResponse{Answer: "plain"}, OutputFormatPlain); got != "Answer: plain\n" {
		t.Fatal("invented usage for a provider without counts", got)
	}
}

func TestStreamChatCompletionAndFailure(t *testing.T) {
	for _, test := range []struct {
		name, body string
		fail       bool
	}{
		{"complete", "event: message\ndata: [REASONING]reason\n\nevent: message\ndata: [MESSAGE]answer\n\nevent: done\ndata: [DONE]\n\n", false},
		{"provider error", "event: error\ndata: Model stream failed\n\n", true},
		{"partial", "event: message\ndata: [MESSAGE]partial\n\n", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/api/v1/chat/to_model" || r.Header.Get("Authorization") != "Bearer fixture-login" {
					t.Errorf("route/auth = %s %q", r.URL.Path, r.Header.Get("Authorization"))
				}
				var body map[string]interface{}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if body["provider_name"] != "Moonshot" || body["instance_name"] != "default" || body["model_name"] != "kimi-k2.5" || body["stream"] != true || body["thinking"] != false {
					t.Errorf("body = %#v", body)
				}
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = w.Write([]byte(test.body))
			}))
			defer server.Close()
			u, _ := url.Parse(server.URL)
			port, _ := strconv.Atoi(u.Port())
			client := NewMultiRAGClient("user")
			client.HTTPClient.Host = u.Hostname()
			client.HTTPClient.Port = port
			client.HTTPClient.LoginToken = "fixture-login"
			client.CurrentModel = &CurrentModel{Provider: "Moonshot", Instance: "default", Model: "kimi-k2.5"}
			cmd, err := NewParser(`STREAM CHAT "hello";`).Parse(false)
			if err != nil {
				t.Fatal(err)
			}
			result, err := client.ExecuteUserCommand(cmd)
			if test.fail {
				if err == nil {
					t.Fatalf("false success = %#v", result)
				}
			} else if err != nil {
				t.Fatal(err)
			} else if result.(*StreamMessageResponse).Message != "answer" {
				t.Fatalf("answer = %#v", result)
			}
		})
	}
}

func TestChatCLIContentArray(t *testing.T) {
	calls := 0
	server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		var body struct {
			Messages []struct {
				Role    string
				Content []map[string]interface{}
			}
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if len(body.Messages) != 1 || body.Messages[0].Role != "user" || len(body.Messages[0].Content) != 2 || body.Messages[0].Content[1]["type"] != "image_url" {
			t.Fatalf("content lost %#v", body)
		}
		fmt.Fprint(w, `{"code":0,"answer":"image answer"}`)
	}))
	defer server.Close()
	u, _ := url.Parse(server.URL)
	port, _ := strconv.Atoi(u.Port())
	client := NewMultiRAGClient("user")
	client.HTTPClient.Host = u.Hostname()
	client.HTTPClient.Port = port
	client.CurrentModel = &CurrentModel{Provider: "vllm", Instance: "fixture", Model: "vision"}
	message := `[{"type":"text","text":"describe"},{"type":"image_url","image_url":{"url":"https://example.com/a.png"}}]`
	cmd := &Command{Params: map[string]interface{}{"message": message}}
	result, err := client.APIChatToModelCommand(cmd)
	if err != nil || result.(*NonStreamResponse).Answer != "image answer" {
		t.Fatalf("result %v %v", result, err)
	}
	for _, input := range []string{`[42]`, `[{"type":"text","text":42}]`} {
		cmd.Params["message"] = input
		if _, err := client.APIChatToModelCommand(cmd); err == nil {
			t.Fatalf("accepted %s", input)
		}
	}
	cmd.Params["message"] = message
	if calls != 1 {
		t.Fatalf("invalid content reached server: %d", calls)
	}
}

func TestChatCLIPreservesBracketText(t *testing.T) {
	server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct{ Messages []struct{ Content string } }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if len(body.Messages) != 1 || body.Messages[0].Content != "[todo] explain this" {
			t.Fatalf("text changed %#v", body)
		}
		fmt.Fprint(w, `{"code":0,"answer":"answer"}`)
	}))
	defer server.Close()
	u, _ := url.Parse(server.URL)
	port, _ := strconv.Atoi(u.Port())
	client := NewMultiRAGClient("user")
	client.HTTPClient.Host = u.Hostname()
	client.HTTPClient.Port = port
	client.CurrentModel = &CurrentModel{Provider: "vllm", Instance: "fixture", Model: "test"}
	if _, err := client.APIChatToModelCommand(&Command{Params: map[string]interface{}{"message": "[todo] explain this"}}); err != nil {
		t.Fatal(err)
	}
}

func TestChatUsesAPITokenWithoutLogin(t *testing.T) {
	for _, stream := range []bool{false, true} {
		srv := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") != "Bearer fixture-api" {
				t.Error("API token missing")
			}
			if stream {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, "event: message\ndata: [MESSAGE]answer\n\nevent: done\ndata: [DONE]\n\n")
			} else {
				fmt.Fprint(w, `{"code":0,"answer":"answer"}`)
			}
		}))
		u, _ := url.Parse(srv.URL)
		port, _ := strconv.Atoi(u.Port())
		client := NewMultiRAGClient("user")
		client.HTTPClient.Host = u.Hostname()
		client.HTTPClient.Port = port
		client.HTTPClient.APIKey = "fixture-api"
		input := `CHAT WITH "model@instance@LocalAI" MESSAGE "hello";`
		if stream {
			input = "STREAM " + input
		}
		cmd, err := NewParser(input).Parse(false)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := client.ExecuteUserCommand(cmd); err != nil {
			t.Fatal(err)
		}
		srv.Close()
	}
}

func TestParseChatMessageUsesCurrentModel(t *testing.T) {
	requests := make(chan map[string]any, 5)
	server := providerKeyServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Path != "/api/v1/chat/to_model" {
			t.Error(r.Method, r.URL.Path)
		}
		var body map[string]any
		dec := json.NewDecoder(r.Body)
		dec.UseNumber()
		if err := dec.Decode(&body); err != nil {
			t.Error(err)
		}
		requests <- body
		fmt.Fprint(w, `{"code":0,"answer":"ok"}`)
	}))
	defer server.Close()
	u, _ := url.Parse(server.URL)
	client := NewMultiRAGClient("user")
	client.HTTPClient.Host = u.Hostname()
	client.HTTPClient.Port, _ = strconv.Atoi(u.Port())
	client.HTTPClient.APIKey = "local"
	execute := func(input string) error {
		cmd, err := NewParser(input).Parse(false)
		if err != nil {
			return err
		}
		if input == "chat message 'hi';" {
			for _, key := range []string{"model_name", "composite_model_name", "model_id"} {
				if _, ok := cmd.Params[key]; ok {
					t.Fatal("unexpected selector", key)
				}
			}
		}
		_, err = client.ExecuteUserCommand(cmd)
		return err
	}
	if execute("chat message 'hi';") == nil {
		t.Fatal("missing selection accepted")
	}
	for _, id := range []string{"", "0", "9223372036854775808", "bad@@openai", "550e8400-e29b-41d4-a716-446655440000"} {
		if execute("use model '"+id+"';") == nil || execute("chat with '"+id+"' message 'hi';") == nil {
			t.Fatal("invalid selection", id)
		}
	}
	for _, input := range []string{"use model 'gpt-4o-mini@primary@openai';", "chat message 'hi';", "chat with '42' message 'hi';", "chat message 'hi';", "use model '9007199254740993';", "chat with 'gpt-4o-mini@primary@openai' message 'hi';", "chat message 'hi';"} {
		if err := execute(input); err != nil {
			t.Fatal(input, err)
		}
	}
	if len(requests) != 5 {
		t.Fatal("unexpected count", len(requests))
	}
	for _, id := range []string{"", "42", "", "", "9007199254740993"} {
		body := <-requests
		if body["messages"].([]any)[0].(map[string]any)["content"] != "hi" {
			t.Fatal(body)
		}
		if id == "" {
			if body["model_id"] != nil || body["provider_name"] != "openai" || body["instance_name"] != "primary" || body["model_name"] != "gpt-4o-mini" {
				t.Fatal(body)
			}
		} else if body["model_id"] != json.Number(id) || body["provider_name"] != nil || body["instance_name"] != nil || body["model_name"] != nil {
			t.Fatal(body)
		}
	}
}
