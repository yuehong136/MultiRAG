package models

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/tokenizer"
)

func TestModelUsageDirectDrivers(t *testing.T) {
	for _, tt := range []struct {
		name, raw     string
		reported      bool
		input, output int
	}{
		{"missing", "null", false, 0, 0},
		{"empty", "{}", false, 0, 0},
		{"null fields", `{"prompt_tokens":null,"output_tokens":null}`, false, 0, 0},
		{"zero", `{"total_tokens":0}`, true, 0, 0},
		{"aliases", `{"input_tokens":3,"output_tokens":4}`, true, 3, 4},
		{"canonical", `{"prompt_tokens":6,"input_tokens":17,"completion_tokens":1}`, true, 6, 1},
	} {
		t.Run(tt.name, func(t *testing.T) {
			peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct{ Stream bool }
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error("invalid provider request")
					return
				}
				if !body.Stream {
					fmt.Fprintf(w, `{"request_id":"req-123","choices":[{"message":{"content":"ok"}}],"usage":%s}`, tt.raw)
					return
				}
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintf(w, "data: %s\n\n", `{"request_id":"req-123","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}`)
				if tt.raw != "null" {
					fmt.Fprintf(w, "data: {\"choices\":[],\"usage\":%s}\n\n", tt.raw)
				}
				fmt.Fprint(w, "data: [DONE]\n\n")
			}))
			defer peer.Close()
			endpoints := map[string]string{"default": peer.URL}
			suffix := URLSuffix{Chat: "chat/completions"}
			for _, driver := range []ModelDriver{NewZhipuAIModel(endpoints, suffix), NewVLLMModel(endpoints, suffix), NewOpenAIModel(endpoints, suffix)} {
				api := &APIConfig{APIKey: stringPtr("fixture-key")}
				messages := []Message{{Role: "user", Content: "hello"}}
				for _, stream := range []bool{false, true} {
					u := common.ModelUsage{Reported: true, TotalTokens: 100}
					if stream {
						var chunks []string
						err := driver.ChatStreamlyWithSender(t.Context(), "model", messages, api, nil, &u, func(delta, reason *string) error {
							if delta != nil {
								chunks = append(chunks, *delta)
							}
							return nil
						})
						if err != nil || strings.Join(chunks, ",") != "ok,[DONE]" {
							t.Fatalf("%T stream %v chunks %v", driver, err, chunks)
						}
					} else {
						reply, err := driver.ChatWithMessages(t.Context(), "model", messages, api, nil, &u)
						if err != nil || reply == nil || (reply.Usage != nil) != tt.reported {
							t.Fatalf("%T reply %v", driver, err)
						}
					}
					if u.Reported != tt.reported || u.InputTokens != tt.input || u.OutputTokens != tt.output || u.TotalTokens != tt.input+tt.output {
						t.Fatalf("%T stream %t snapshot %+v", driver, stream, u)
					}
					if _, ok := driver.(*ZhipuAIModel); ok && u.RequestID != "req-123" {
						t.Fatal("missing Zhipu request ID")
					}
				}
			}
		})
	}
}

func TestModelUsageInterruptedStreamDoesNotCommit(t *testing.T) {
	peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "data: %s\n\ndata: [DONE]\n\n", `{"request_id":"id-fixture-key","choices":[{"delta":{"content":"ok"}}],"usage":{"total_tokens":7}}`)
	}))
	defer peer.Close()
	key, name := "fixture-key", "test"
	api := &APIConfig{Context: tokenizer.WithRunUsage(t.Context()), APIKey: &key}
	driver := NewZhipuAIModel(map[string]string{"default": peer.URL}, URLSuffix{Chat: "chat/completions"})
	model := NewChatModel(driver, &name, api)
	for _, value := range []string{"id-fixture-key", "id\nvalue", strings.Repeat("a", 129)} {
		if safeRequestID(value, api) != "" {
			t.Fatal("unsafe identifier")
		}
	}
	u := common.ModelUsage{}
	err := model.ChatStreamlyWithSender(api.Context, []Message{{Role: "user", Content: "hello"}}, nil, &u, func(delta, reason *string) error {
		if delta != nil && *delta == "[DONE]" {
			return io.ErrClosedPipe
		}
		return nil
	})
	if !errors.Is(err, io.ErrClosedPipe) || u.RequestID != "" || u.Reported || u.TotalTokens != 0 || u.ErrorMessage == "" {
		t.Fatal("committed canceled stream")
	}
	if _, _, total, calls := tokenizer.GetRunUsage(api.Context).Snapshot(); total != 0 || calls != 0 {
		t.Fatal("charged canceled stream")
	}
}

func TestModelUsageZeroSuppressesToolEstimate(t *testing.T) {
	ctx := tokenizer.WithRunUsage(t.Context())
	if recordToolUsage(ctx, &TokenUsage{}, "real words") != 0 {
		t.Fatal("zero became an estimate")
	}
	if _, _, total, calls := tokenizer.GetRunUsage(ctx).Snapshot(); total != 0 || calls != 1 {
		t.Fatal("reported zero was dropped")
	}
	if recordToolUsage(ctx, nil, "real words") <= 0 {
		t.Fatal("missing usage lost established estimate")
	}
}

func TestModelUsageUnmeteredCalls(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/embeddings":
			io.WriteString(w, `{"data":[{"index":0,"embedding":[0,1]}]}`)
		case "/rerank":
			io.WriteString(w, `{"results":[{"index":0,"relevance_score":0.75}]}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	driver := NewZhipuAIModel(map[string]string{"default": server.URL}, URLSuffix{Embedding: "embeddings", Rerank: "rerank"})
	name := "glm"
	api := &APIConfig{APIKey: stringPtr("fixture")}
	for _, u := range []*common.ModelUsage{nil, {UserID: "owner"}} {
		result, err := driver.Embed(t.Context(), &name, []string{"query"}, api, nil, u)
		if err != nil || len(result) != 1 || len(result[0].Embedding) != 2 {
			t.Fatalf("embedding: %v", err)
		}
		ranked, err := driver.Rerank(t.Context(), &name, "query", []string{"document"}, api, nil, u)
		if err != nil || len(ranked.Data) != 1 || ranked.Data[0].RelevanceScore != 0.75 {
			t.Fatalf("rerank: %v", err)
		}
		if u != nil && *u != (common.ModelUsage{UserID: "owner"}) {
			t.Fatal("unreported usage was populated")
		}
	}
}

func TestModelUsageSuppressesBedrockCredentialsInRequestID(t *testing.T) {
	api := bedrockTestAPI()
	for _, secret := range []string{"AKIDEXAMPLE", "controlled-secret", "controlled-token"} {
		if safeRequestID("turn-"+secret, api) != "" {
			t.Fatal("echoed a credential")
		}
	}
	if safeRequestID("turn-42", api) != "turn-42" {
		t.Fatal("dropped safe identifier")
	}
}
