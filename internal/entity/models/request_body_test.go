package models

import (
	"reflect"
	"testing"
)

func TestSharedChatRequestOptions(t *testing.T) {
	messages := []Message{
		{Role: "user", Content: []map[string]any{{"type": "text", "text": "read"}, {"type": "image_url", "image_url": map[string]any{"url": "https://example.invalid/image"}}}},
		{Role: "assistant", ToolCalls: []map[string]any{{"id": "one", "type": "function", "function": map[string]any{"name": "lookup", "arguments": "{}"}}}, ReasoningContent: stringPtr("prior")},
		{Role: "tool", ToolCallID: "one", Content: "result"},
	}
	for _, tc := range []struct {
		name        string
		build       func(string, []Message, *ChatConfig, bool) (map[string]any, error)
		temperature any
	}{
		{"DeepSeek", deepSeekChatBody, nil},
		{"SiliconFlow", siliconFlowChatBody, nil},
		{"MiniMax", minimaxChatBody, nil},
		{"Moonshot", moonshotChatBody, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, stream := range []bool{false, true} {
				empty, err := tc.build("test", messages, nil, stream)
				if err != nil || empty["temperature"] != tc.temperature || empty["tool_choice"] != nil || empty["thinking"] != nil || empty["stop"] != nil {
					t.Fatalf("defaults: %v, %v", empty, err)
				}
				zero, none, off, opposite, stops := 0., 0, false, !stream, []string{}
				options := &ChatConfig{Stream: &opposite, Temperature: &zero, MaxTokens: &none, TopP: &zero, DoSample: &off, Stop: &stops, Tools: []map[string]any{{"type": "function"}}}
				body, err := tc.build("test", messages, options, stream)
				if err != nil {
					t.Fatal(err)
				}
				for field, want := range map[string]any{"model": "test", "messages": messages, "tools": options.Tools, "tool_choice": "auto", "stop": stops, "max_tokens": 0, "temperature": 0., "top_p": 0., "do_sample": false, "stream": stream} {
					if got, ok := body[field]; !ok || !reflect.DeepEqual(got, want) {
						t.Errorf("%s = %#v, want %#v", field, got, want)
					}
				}
				options.ToolChoice = stringPtr("required")
				other, err := tc.build("test", messages, options, stream)
				if err != nil || other["tool_choice"] != "required" || body["tool_choice"] != "auto" {
					t.Fatal("tool choice leaked or ignored", err)
				}
				options.Tools = nil
				bare, err := tc.build("test", messages, options, stream)
				if err != nil || bare["tool_choice"] != nil || bare["tools"] != nil {
					t.Fatal("unbound tool choice", err)
				}
				if _, err := tc.build("test", []Message{{Role: "tool", Content: "unbound"}}, options, stream); err == nil {
					t.Error("accepted unbound tool response")
				}
			}
		})
	}
}

func TestSharedChatProviderReasoning(t *testing.T) {
	messages := []Message{{Role: "user", Content: "query"}}
	on, off := true, false
	for _, stream := range []bool{false, true} {
		for _, tc := range []struct {
			effort *string
			mode   string
			want   any
		}{
			{nil, "enabled", "high"}, {stringPtr("default"), "enabled", "high"},
			{stringPtr("high"), "enabled", "high"}, {stringPtr("max"), "enabled", "max"},
			{stringPtr("none"), "disabled", nil}, {stringPtr("low"), "disabled", nil}, {stringPtr("medium"), "disabled", nil},
		} {
			cfg := &ChatConfig{Thinking: &on, Effort: tc.effort}
			body, err := deepSeekChatBody("chat", messages, cfg, stream)
			if err != nil || !reflect.DeepEqual(body["thinking"], map[string]string{"type": tc.mode}) || body["reasoning_effort"] != tc.want || cfg.Thinking != &on {
				t.Errorf("DeepSeek effort: %v %v", body, err)
			}
		}
		if _, err := deepSeekChatBody("chat", messages, &ChatConfig{Thinking: &on, Effort: stringPtr("invalid")}, stream); err == nil {
			t.Error("unknown effort accepted")
		}
		cfg := &ChatConfig{Thinking: &off}
		body, err := deepSeekChatBody("chat", messages, cfg, stream)
		if err != nil || !reflect.DeepEqual(body["thinking"], map[string]string{"type": "disabled"}) || body["reasoning_effort"] != nil {
			t.Fatal("explicit off", err)
		}
		for _, tc := range []struct {
			name     string
			thinking *bool
			want     any
		}{
			{"QwEn3-8b", nil, false}, {"Qwen3-8b", &on, true}, {"other", &off, false}, {"other", nil, nil},
		} {
			body, err := siliconFlowChatBody(tc.name, messages, &ChatConfig{Thinking: tc.thinking}, stream)
			if err != nil || body["enable_thinking"] != tc.want {
				t.Errorf("%s: %v, %v", tc.name, body, err)
			}
		}
		for _, name := range []string{"sonar-ReAsoning-pro", "sonar"} {
			body, err := perplexityChatBody(name, messages, &ChatConfig{Effort: stringPtr("high")}, stream)
			if err != nil || name == "sonar" && body["reasoning_effort"] != nil || name != "sonar" && body["reasoning_effort"] != "high" {
				t.Errorf("%s: %v, %v", name, body, err)
			}
		}
	}
}

func TestTemperatureIsOnlySentWhenSelected(t *testing.T) {
	message := []Message{{Role: "user", Content: "prompt"}}
	for name, build := range map[string]func(string, []Message, *ChatConfig, bool) (map[string]any, error){
		"Aliyun": aliyunChatBody, "DeepSeek": deepSeekChatBody, "MiniMax": minimaxChatBody, "Moonshot": moonshotChatBody,
		"Qiniu": qiniuChatBody, "OrcaRouter": orcaRouterChatBody, "TokenHub": validatedHostedChatBody, "HuggingFace": huggingFaceChatBody,
	} {
		for _, stream := range []bool{false, true} {
			zero := 0.
			for _, config := range []*ChatConfig{nil, {}, {Temperature: &zero}} {
				body, err := build("test", message, config, stream)
				value, ok := body["temperature"]
				if err != nil || ok != (config != nil && config.Temperature != nil) || ok && value != zero {
					t.Errorf("%s stream=%v temperature=%v present=%t err=%v", name, stream, value, ok, err)
				}
			}
		}
	}
}
