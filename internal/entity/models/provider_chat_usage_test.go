package models

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	"multirag/internal/common"
)

func usageDriver(t *testing.T, provider, endpoint string) ModelDriver {
	t.Helper()
	suffix := URLSuffix{Chat: "chat/completions", Embedding: "embeddings", Rerank: "rerank"}
	urls := map[string]string{"default": endpoint}
	switch provider {
	case "groq", "stepfun":
		d, err := NewModelFactory().CreateModelDriver(provider, urls, suffix)
		if err != nil {
			t.Fatal(err)
		}
		return d
	case "gitee":
		return NewGiteeModel(urls, suffix)
	case "hunyuan":
		return NewHunyuanModel(urls, suffix)
	case "jiekouai":
		return NewJieKouAIModel(urls, suffix)
	case "openrouter":
		return NewOpenRouterModel(urls, suffix)
	case "jina":
		return NewJinaModel(urls, suffix)
	case "baichuan":
		return NewBaichuanModel(urls, suffix)
	case "orcarouter":
		return NewOrcaRouterModel(urls, suffix)
	case "novita":
		return NewNovitaModel(urls, suffix)
	case "longcat":
		return NewLongCatModel(urls, suffix)
	case "cohere":
		return NewCoHereModel(urls, suffix)
	case "ppio":
		return NewPPIOModel(urls, suffix)
	case "aliyun":
		return NewAliyunModel(urls, suffix)
	case "huaweicloud":
		return NewHuaweiCloudModel(urls, suffix)
	case "qiniu":
		return NewQiniuModel(urls, suffix)
	case "siliconflow":
		return NewSiliconFlowModel(urls, suffix)
	case "volcengine":
		return NewVolcEngine(urls, suffix)
	case "baidu":
		return NewBaiduModel(urls, suffix)
	case "mistral":
		return NewMistralModel(urls, suffix)
	case "minimax":
		return NewMinimaxModel(urls, suffix)
	case "moonshot":
		return NewMoonshotModel(urls, suffix)
	}
	t.Fatal("unknown case", provider)
	return nil
}

func TestProviderChatUsageSnapshots(t *testing.T) {
	for _, p := range []string{"aliyun", "huaweicloud", "qiniu", "siliconflow", "volcengine", "baidu", "mistral", "minimax", "moonshot", "baichuan", "orcarouter", "novita", "longcat", "ppio", "gitee", "hunyuan", "jiekouai", "openrouter", "stepfun", "groq"} {
		t.Run(p, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if json.NewDecoder(r.Body).Decode(&body) != nil || r.URL.Path != "/chat/completions" || r.Header.Get("Authorization") != "Bearer sample-credential" {
					t.Error("wrong provider request")
					return
				}
				if body["temperature"] != float64(0) {
					t.Error("explicit zero temperature lost")
				}
				if body["stream"] != true {
					if body["stream_options"] != nil {
						t.Error("stream options on ordinary request")
					}
					fmt.Fprint(w, `{"id":"chat-1","choices":[{"message":{"content":"answer","reasoning_content":"reason"}}],"usage":{"prompt_tokens":3,"completion_tokens":5}}`)
					return
				}
				switch p {
				case "aliyun", "qiniu", "siliconflow", "volcengine", "longcat", "ppio", "gitee", "hunyuan", "jiekouai", "openrouter", "stepfun":
					if fields, ok := body["stream_options"].(map[string]any); !ok || fields["include_usage"] != true {
						t.Error("stream missing include_usage")
					}
				}
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintln(w, `data: {"id":"stream-1","choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}],"usage":{"total_tokens":1}}`)
				fmt.Fprintln(w)
				fmt.Fprintln(w, `data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":5,"total_tokens":8}}`)
				fmt.Fprintln(w)
				fmt.Fprint(w, "data: [DONE]\n\n")
			}))
			defer server.Close()
			d := usageDriver(t, p, server.URL)
			key := "sample-credential"
			api := &APIConfig{APIKey: &key}
			messages := []Message{{Role: "user", Content: "message"}}
			zero := float64(0)
			conf := &ChatConfig{Temperature: &zero, collectUsage: true}
			u := common.ModelUsage{RequestID: "stale", Reported: true, TotalTokens: 101}
			response, err := d.ChatWithMessages(t.Context(), "model", messages, api, conf, &u)
			if err != nil || response == nil || response.Usage == nil || response.Usage.TotalTokens != 8 || u.Type != "chat" || !u.Reported || u.InputTokens != 3 || u.OutputTokens != 5 || u.TotalTokens != 8 || u.RequestID != "chat-1" {
				t.Errorf("chat: %v, %+v", err, u)
			}
			for _, fail := range []bool{false, true} {
				u.Type = "caller-owned"
				var text []string
				err = d.ChatStreamlyWithSender(t.Context(), "model", messages, api, conf, &u, func(s, _ *string) error {
					if s != nil {
						text = append(text, *s)
						if fail && *s == "[DONE]" {
							return io.ErrClosedPipe
						}
					}
					return nil
				})
				if fail {
					if err == nil || u.Reported || u.RequestID != "" || u.TotalTokens != 0 || conf.UsageResult != nil {
						t.Errorf("usage survived failed sender: %v %+v", err, u)
					}
					continue
				}
				if err != nil || strings.Join(text, "|") != "answer|[DONE]" || !u.Reported || u.InputTokens != 3 || u.OutputTokens != 5 || u.TotalTokens != 8 || u.RequestID != "stream-1" || u.Type != "caller-owned" || conf.UsageResult == nil || conf.UsageResult.TotalTokens != 8 {
					t.Errorf("stream: %v, %+v, %q", err, u, text)
				}
			}
		})
	}
}

func TestVolcMaxUsageRejectsTruncation(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil || body["reasoning_effort"] != "max" {
			t.Error("max effort not sent")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintln(w, `data: {"id":"stream","choices":[{"delta":{"content":"partial"}}],"usage":{"total_tokens":8}}`)
		fmt.Fprintln(w)
	}))
	defer server.Close()
	driver := usageDriver(t, "volcengine", server.URL)
	enabled := true
	var u common.ModelUsage
	var text string
	err := driver.ChatStreamlyWithSender(t.Context(), "model", []Message{{Role: "user", Content: "test"}}, &APIConfig{APIKey: stringPtr("local-key")}, &ChatConfig{Thinking: &enabled, Effort: stringPtr("max")}, &u, func(value, _ *string) error {
		if value != nil {
			text += *value
		}
		return nil
	})
	if err == nil || text != "partial" || u.Reported || u.RequestID != "" {
		t.Fatal(err, text, u)
	}
}

func TestProviderNilUsageConfig(t *testing.T) {
	for _, provider := range []string{"baichuan", "orcarouter", "longcat", "novita", "ppio", "gitee", "hunyuan", "jiekouai", "openrouter", "stepfun", "groq"} {
		t.Run(provider, func(t *testing.T) {
			s := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, "data: "+`{"id":"test","choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}]}`+"\n\ndata: "+`{"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6,"completion_tokens_details":{"reasoning_tokens":1}}}`+"\n\ndata: [DONE]\n\n")
			}))
			defer s.Close()
			d := usageDriver(t, provider, s.URL)
			var usage common.ModelUsage
			err := d.ChatStreamlyWithSender(t.Context(), "test", []Message{{Role: "user", Content: "test"}}, &APIConfig{APIKey: stringPtr("fixture")}, nil, &usage, func(_, _ *string) error { return nil })
			if err != nil || !usage.Reported || usage.TotalTokens != 6 || usage.InputTokens != 4 || usage.OutputTokens != 2 || usage.RequestID != "test" {
				t.Fatal(err, usage)
			}
		})
	}
}

func TestHostedChatUsageAndReasoning(t *testing.T) {
	for _, sample := range []struct {
		provider, msg, counts, thought string
		tokens                         int
	}{
		{"groq", `{"content":"answer","reasoning":"secondary","reasoning_content":"primary"}`, `{"prompt_tokens":18,"completion_tokens":556,"total_tokens":574}`, "primary", 574},
		{"groq", `{"content":"answer","reasoning":"alias"}`, "null", "alias", 0},
		{"stepfun", `{"content":null,"reasoning":"primary","reasoning_content":"secondary"}`, `{"prompt_tokens":18,"completion_tokens":556,"completion_tokens_details":{"reasoning_tokens":70},"prompt_tokens_details":{"cached_tokens":8}}`, "primary", 574},
		{"stepfun", `{"content":"answer","reasoning":"","reasoning_content":"fallback"}`, `{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}`, "fallback", 0},
	} {
		t.Run(sample.provider+"/"+sample.thought, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				fmt.Fprintf(w, `{"id":"request-id","choices":[{"message":%s}],"usage":%s}`, sample.msg, sample.counts)
			}))
			defer server.Close()
			driver := usageDriver(t, sample.provider, server.URL)
			u := common.ModelUsage{RequestID: "previous", TotalTokens: 5, Reported: true}
			response, err := driver.ChatWithMessages(t.Context(), "model", []Message{{Role: "user", Content: "hello"}}, &APIConfig{APIKey: stringPtr("local")}, nil, &u)
			if err != nil || response.ReasoningContent == nil || *response.ReasoningContent != sample.thought || u.TotalTokens != sample.tokens || u.RequestID != "request-id" {
				t.Fatalf("response=%#v usage=%+v err=%v", response, u, err)
			}
			if sample.tokens == 0 {
				if response.Usage != nil || u.Reported || u.InputTokens != 0 || u.OutputTokens != 0 {
					t.Fatalf("missing usage counted: %+v", u)
				}
			} else if !u.Reported || u.InputTokens != 18 || u.OutputTokens != 556 || response.Usage == nil || response.Usage.TotalTokens != 574 {
				t.Fatalf("incorrect totals: %+v", u)
			}
		})
	}
}

func TestHostedReasoningUsageTail(t *testing.T) {
	for _, p := range []string{"stepfun", "longcat"} {
		t.Run(p, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var req map[string]any
				if json.NewDecoder(r.Body).Decode(&req) != nil {
					t.Error("invalid request")
					return
				}
				options, _ := req["stream_options"].(map[string]any)
				if options["include_usage"] != true || req["stream"] != true || req["reasoning_effort"] != nil || (p == "longcat" && req["stop"] != nil) {
					t.Error("unexpected streaming parameters")
				}
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintln(w, `data: {"id":"reason1","choices":[{"delta":{"reasoning_content":"part","reasoning":"alias"}}],"usage":null}`)
				fmt.Fprintln(w)
				fmt.Fprintln(w, `data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}]}`)
				fmt.Fprintln(w)
				fmt.Fprintln(w, `data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":8,"total_tokens":18,"completion_tokens_details":{"reasoning_tokens":5}}}`)
				fmt.Fprintln(w)
				fmt.Fprint(w, "data: [DONE]\n\n")
			}))
			defer server.Close()
			d := usageDriver(t, p, server.URL)
			api := &APIConfig{APIKey: stringPtr("local")}
			u := common.ModelUsage{TotalTokens: 300, Reported: true}
			stop := []string{"END"}
			conf := &ChatConfig{collectUsage: true, Stop: &stop, Effort: stringPtr("high")}
			var text, note string
			err := d.ChatStreamlyWithSender(t.Context(), "provider", []Message{{Role: "user", Content: "hello"}}, api, conf, &u, func(answer, reason *string) error {
				if answer != nil {
					text += *answer
				}
				if reason != nil {
					note += *reason
				}
				return nil
			})
			want := "part"
			if p == "stepfun" {
				want = "alias"
			}
			if err != nil || text != "answer[DONE]" || note != want || u.RequestID != "reason1" || !u.Reported || u.TotalTokens != 18 || u.InputTokens != 10 || u.OutputTokens != 8 || conf.UsageResult == nil || conf.UsageResult.TotalTokens != 18 {
				t.Fatalf("text=%q thought=%q usage=%+v err=%v", text, note, u, err)
			}
		})
	}
}
