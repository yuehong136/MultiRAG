package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/cloudwego/eino/schema"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/common"
)

func greenPTFixture(t *testing.T, base string) (*GreenPTModel, *APIConfig) {
	t.Helper()
	urls := map[string]string{"default": base}
	driver, err := NewModelFactory().CreateModelDriver("GreenPT", urls, URLSuffix{Chat: "v1/chat/completions", Models: "v1/models", Embedding: "v1/embeddings", Rerank: "v1/rerank", ASR: "v1/listen"})
	if err != nil || driver.Name() != "GreenPT" || urls["default"] != base {
		t.Fatal("registration or endpoint mutation", err)
	}
	return driver.(*GreenPTModel), &APIConfig{APIKey: stringPtr("fixture")}
}

func TestGreenPTDiscovery(t *testing.T) {
	responses := []string{
		`{"data":[{"id":"glm-5.2"},{"id":"kimi-k2.7-code"},{"id":"green-s-pro"},{"id":"green-s"},{"id":"qwen3-embedding-8b"},{"id":"green-rerank"},{"id":"green-embedding"},{"id":"chat-alias"},{"id":"tts"}]}`,
		`{"data":[{"id":""}]}`, `{"data":[{"id":"x"},{"id":"x"}]}`, `{"data":[],"has_more":true}`, `{"data":[{"id":"bad@id"}]}`, `{"data":[],"error":"secret"}`, `{"data":[]}`}
	var next atomic.Int32
	s := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/proxy/v1/models" || r.Method != "GET" || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("incorrect inventory request")
		}
		fmt.Fprint(w, responses[next.Add(1)-1])
	}))
	defer s.Close()
	d, api := greenPTFixture(t, s.URL+"/proxy/v1/")
	items, err := d.ListModels(t.Context(), api)
	if err != nil || len(items) != 8 {
		t.Fatal(items, err)
	}
	for i, kind := range []string{"chat", "chat", "speech2text", "speech2text", "embedding", "rerank", "embedding", "chat"} {
		row := items[i]
		limit := []int{1000000, 262144, 0, 0, 32768, 32768, 32768, 8192}[i]
		if !slices.Equal(row.ModelTypes, []string{kind}) || row.MaxTokens == nil || *row.MaxTokens != limit || (row.Tools != nil && row.Tools.Support) != (i < 2) {
			t.Fatal(row)
		}
	}
	for range responses[1:] {
		if err := d.CheckConnection(t.Context(), api); err == nil || strings.Contains(err.Error(), "secret") {
			t.Fatal("accepted invalid inventory", err)
		}
	}
}

func TestGreenPTModelCalls(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var in map[string]any
		if r.Method != "POST" || r.Header.Get("Authorization") != "Bearer fixture" || json.NewDecoder(r.Body).Decode(&in) != nil {
			t.Error("incorrect request")
			return
		}
		switch r.URL.Path {
		case "/proxy/v1/chat/completions":
			if in["model"] != "glm-5.2" {
				t.Error("model mismatch")
			}
			if in["stream"] != true {
				fmt.Fprint(w, `{"choices":[{"message":{"content":"text"},"finish_reason":"stop"}],"usage":{"total_tokens":11}}`)
				return
			}
			w.Header().Set("Content-Type", "text/event-stream")
			if in["tools"] != nil {
				fmt.Fprint(w, `data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"t-1","type":"function","function":{"name":"read","arguments":"{\"a\":"}}]}}]}

data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"1}"}}]},"finish_reason":"tool_calls"}]}

`)
			} else {
				fmt.Fprint(w, `data: {"choices":[{"delta":{"content":"part"},"finish_reason":"stop"}]}

`)
			}
			fmt.Fprint(w, "data: {\"choices\":[],\"usage\":{\"total_tokens\":12}}\n\ndata: [DONE]\n\n")
		case "/proxy/v1/embeddings":
			if in["model"] != "green-embedding" || in["encoding_format"] != "float" {
				t.Error("wrong vector format")
			}
			fmt.Fprint(w, `{"data":[{"index":1,"embedding":[1,2]},{"index":0,"embedding":[3,4]}],"usage":{"total_tokens":7}}`)
		case "/proxy/v1/rerank":
			if in["model"] != "green-rerank" || in["top_n"] != float64(1) {
				t.Error("wrong ranking request")
			}
			fmt.Fprint(w, `{"results":[{"index":1,"relevance_score":0.25}],"usage":{"total_tokens":5}}`)
		default:
			t.Error("unexpected path", r.URL.Path)
		}
	}))
	defer server.Close()
	d, api := greenPTFixture(t, server.URL+"/proxy")
	ctx := t.Context()
	name := "glm-5.2"
	u := new(common.ModelUsage)
	history := []Message{{Role: "user", Content: "hi"}}
	res, err := d.ChatWithMessages(ctx, name, history, api, nil, u)
	if err != nil || res == nil || *res.Answer != "text" || u.TotalTokens != 11 {
		t.Fatal("chat", res, u, err)
	}
	var frames []string
	err = d.ChatStreamlyWithSender(ctx, name, history, api, nil, u, func(text, _ *string) error {
		if text != nil {
			frames = append(frames, *text)
		}
		return nil
	})
	if err != nil || !slices.Equal(frames, []string{"part", "[DONE]"}) || u.TotalTokens != 12 {
		t.Fatal("stream", frames, u, err)
	}
	model := NewEinoChatModel(NewChatModel(d, &name, api), nil)
	tools := []*schema.ToolInfo{{Name: "read"}}
	if _, err := model.WithTools(tools); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal(err)
	}
	api.ModelInfo = &Model{Tools: &ModelTools{Support: true}}
	bound, err := model.WithTools(tools)
	if err != nil {
		t.Fatal(err)
	}
	stream, err := bound.Stream(ctx, []*schema.Message{schema.UserMessage("read")})
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()
	msg, err := stream.Recv()
	if err != nil || len(msg.ToolCalls) != 1 || msg.ToolCalls[0].Function.Name != "read" || msg.ToolCalls[0].Function.Arguments != `{"a":1}` {
		t.Fatal("tool stream", msg, err)
	}
	if _, err = stream.Recv(); err != io.EOF {
		t.Fatal("tool terminal", err)
	}
	texts := []string{"hello", "world"}
	vectors, err := d.Embed(ctx, stringPtr("green-embedding"), texts, api, nil, u)
	if err != nil || len(vectors) != 2 || !slices.Equal(vectors[0].Embedding, []float64{3, 4}) || u.TotalTokens != 7 {
		t.Fatal("vectors", vectors, u, err)
	}
	scores, err := d.Rerank(ctx, stringPtr("green-rerank"), "hi", texts, api, &RerankConfig{TopN: 1}, u)
	if err != nil || len(scores.Data) != 1 || scores.Data[0].Index != 1 || u.TotalTokens != 5 {
		t.Fatal("rank", scores, u, err)
	}
}

func TestGreenPTListen(t *testing.T) {
	var count atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		bytes, err := io.ReadAll(r.Body)
		if err != nil || string(bytes) != "sample" || r.Method != "POST" || r.URL.Path != "/proxy/v1/listen" || r.URL.Query().Encode() != "language=en&model=green-s&punctuate=true" || r.Header.Get("Content-Type") != "audio/wav" || r.Header.Get("Authorization") != "Token fixture" {
			t.Error("incorrect listen request")
		}
		switch count.Add(1) {
		case 1:
			fmt.Fprint(w, `{"results":{"channels":[{"alternatives":[{"transcript":" trim " }]}]}}`)
		case 2:
			fmt.Fprint(w, `{"results":{"channels":[]}}`)
		case 3:
			fmt.Fprint(w, `{"results":{"channels":[{"alternatives":[{"transcript":false}]}]}}`)
		case 4:
			fmt.Fprint(w, `{"results":{"channels":[{"alternatives":[{"transcript":" "}]}]}}`)
		case 5:
			http.Error(w, "vendor-secret", 401)
		case 6:
			<-r.Context().Done()
		default:
			t.Error("unexpected provider request")
		}
	}))
	defer server.Close()
	d, api := greenPTFixture(t, server.URL+"/proxy/v1")
	name := stringPtr("green-s")
	for _, invalid := range []map[string]any{{"model": "other"}, {"url": server.URL}, {"callback": "external"}, {"language": "en\n"}, {"token": "private"}} {
		if _, err := d.TranscribeAudio(t.Context(), name, []byte("sample"), api, &ASRConfig{Params: invalid}, nil); err == nil {
			t.Fatal("unsafe options")
		}
	}
	cfg := &ASRConfig{Language: []string{"en"}, Format: "wav", Params: map[string]any{"punctuate": true}}
	result, err := d.TranscribeAudio(t.Context(), name, []byte("sample"), api, cfg, nil)
	if err != nil || result == nil || *result.Text != "trim" {
		t.Fatal(err)
	}
	for range 4 {
		if _, err := d.TranscribeAudio(t.Context(), name, []byte("sample"), api, cfg, nil); err == nil || strings.Contains(err.Error(), "vendor-secret") {
			t.Fatal("accepted invalid speech", err)
		}
	}
	ctx, cancel := context.WithTimeout(t.Context(), 300*time.Millisecond)
	defer cancel()
	if _, err := d.TranscribeAudio(ctx, name, []byte("sample"), api, cfg, nil); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
}

func TestGreenPTThinkingSelection(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, thinking := range []*bool{nil, new(true), new(false)} {
			body, err := greenPTChatBody("model", []Message{{Role: "user", Content: "question"}}, &ChatConfig{Thinking: thinking}, stream)
			if err != nil || body["enable_thinking"] != nil {
				t.Fatal("unexpected body", err, body)
			}
			if thinking == nil {
				if _, ok := body["thinking"]; ok {
					t.Fatal("implicit thinking option")
				}
				continue
			}
			mode := "disabled"
			if *thinking {
				mode = "enabled"
			}
			if body["thinking"].(map[string]string)["type"] != mode {
				t.Fatal("incorrect explicit thinking", body)
			}
		}
	}
}
