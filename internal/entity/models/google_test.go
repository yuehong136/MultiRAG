package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"google.golang.org/genai"
)

func googleTestConfig() (string, string, *APIConfig) {
	name, message, key := "gemini-2.5-flash", "hello", "fixture-key"
	return name, message, &APIConfig{APIKey: &key}
}

func TestGoogleChatSDKRequestAndThoughtSeparation(t *testing.T) {
	for _, thinking := range []bool{true, false} {
		t.Run(fmt.Sprint(thinking), func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "POST" || r.URL.Path != "/v1beta/models/gemini-2.5-flash:generateContent" {
					t.Errorf("unexpected SDK endpoint %s %s", r.Method, r.URL.Path)
				}
				if r.Header.Get("x-goog-api-key") != "fixture-key" || r.URL.Query().Has("key") || r.Header.Get("Authorization") != "" {
					t.Error("API key must use SDK header")
				}
				var body struct {
					GenerationConfig struct {
						ThinkingConfig struct {
							IncludeThoughts bool
							ThinkingBudget  *int
						}
					}
					Contents []struct{ Role string }
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if body.GenerationConfig.ThinkingConfig.IncludeThoughts != thinking {
					t.Error("thinking flag not passed to SDK")
				}
				if !thinking && (body.GenerationConfig.ThinkingConfig.ThinkingBudget == nil || *body.GenerationConfig.ThinkingConfig.ThinkingBudget != 0) {
					t.Error("explicit false must disable thinking")
				}
				fmt.Fprint(w, `{"candidates":[{"content":{"parts":[{"text":"thought","thought":true},{"text":"answer"},{"text":" tail"}]}}]}`)
			}))
			defer server.Close()
			g := NewGoogleModel(map[string]string{"default": "http://127.0.0.1:1", "custom": server.URL}, URLSuffix{})
			name, message, api := googleTestConfig()
			region := "custom"
			api.Region = &region
			response, err := g.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: message}}, api, &ChatConfig{Thinking: &thinking}, nil)
			if err != nil {
				t.Fatal(err)
			}
			if *response.Answer != "answer tail" {
				t.Fatalf("answer %q", *response.Answer)
			}
			want := ""
			if thinking {
				want = "thought"
			}
			if *response.ReasoningContent != want {
				t.Fatalf("reasoning %q", *response.ReasoningContent)
			}
		})
	}
}

func TestGoogleEmptyChatResponses(t *testing.T) {
	for _, response := range []string{`{}`, `{"candidates":[]}`, `{"candidates":[{}]}`, `{"candidates":[{"content":{}}]}`, `{"candidates":[{"content":{"parts":[]}}]}`} {
		t.Run(response, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, response) }))
			defer server.Close()
			g := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
			name, message, api := googleTestConfig()
			if result, err := g.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: message}}, api, nil, nil); err == nil || result != nil {
				t.Fatalf("empty reply returned success: %v %v", result, err)
			}
		})
	}
}

func TestGoogleStreamingEmptyChunksOrderAndCallbackFailure(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1beta/models/gemini-2.5-flash:streamGenerateContent" || r.URL.Query().Get("alt") != "sse" {
			t.Error("wrong SDK stream path")
		}
		var body map[string]any
		json.NewDecoder(r.Body).Decode(&body)
		if body["generationConfig"] == nil {
			t.Error("stream dropped generation config")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "data: {}\n\ndata: {\"candidates\":[{\"content\":{\"parts\":[]}}]}\n\ndata: {\"candidates\":[{\"finishReason\":\"STOP\",\"content\":{\"parts\":[{\"text\":\"reason\",\"thought\":true},{\"text\":\"answer\"}]}}]}\n\n")
	}))
	defer server.Close()
	g := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
	name, message, api := googleTestConfig()
	thinking := true
	var events []string
	sender := func(answer, reason *string) error {
		if reason != nil {
			events = append(events, "r:"+*reason)
		}
		if answer != nil {
			events = append(events, "a:"+*answer)
		}
		return nil
	}
	if err := g.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: message}}, api, &ChatConfig{Thinking: &thinking}, nil, sender); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(events, []string{"r:reason", "a:answer", "a:[DONE]"}) {
		t.Fatalf("events %v", events)
	}
	failed := errors.New("callback failed")
	if err := g.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: message}}, api, nil, nil, func(*string, *string) error { return failed }); !errors.Is(err, failed) {
		t.Fatalf("callback error %v", err)
	}
}

func TestGoogleModelPaginationAndConnection(t *testing.T) {
	var requests atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		if r.URL.Path != "/v1beta/models" {
			t.Errorf("list path %s", r.URL.Path)
		}
		switch r.URL.Query().Get("pageToken") {
		case "":
			fmt.Fprint(w, `{"models":[{"name":"models/first","supportedGenerationMethods":["generateContent"]}],"nextPageToken":"next"}`)
		case "next":
			fmt.Fprint(w, `{"models":[{"name":"models/second","supportedGenerationMethods":["embedContent"]}]}`)
		default:
			t.Error("wrong page token")
		}
	}))
	defer server.Close()
	g := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
	_, _, api := googleTestConfig()
	names, err := discoveredModelNames(g.ListModels(t.Context(), api))
	if err != nil || !reflect.DeepEqual(names, []string{"first", "second"}) {
		t.Fatalf("names %v err %v", names, err)
	}
	if err := g.CheckConnection(t.Context(), api); err != nil {
		t.Fatal(err)
	}
	if requests.Load() != 4 {
		t.Fatalf("requests %d", requests.Load())
	}
}

func TestGooglePageErrorsAndEmptyListing(t *testing.T) {
	for _, mode := range []string{"error", "empty", "cycle"} {
		t.Run(mode, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if mode == "empty" {
					fmt.Fprint(w, `{"models":[]}`)
					return
				}
				if mode == "cycle" || r.URL.Query().Get("pageToken") == "" {
					fmt.Fprint(w, `{"models":[{"name":"first"}],"nextPageToken":"again"}`)
					return
				}
				w.WriteHeader(403)
				fmt.Fprint(w, `{"error":{"code":403,"message":"fixture-key secret internal","status":"PERMISSION_DENIED"}}`)
			}))
			defer server.Close()
			g := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
			_, _, api := googleTestConfig()
			names, err := discoveredModelNames(g.ListModels(t.Context(), api))
			if mode == "empty" {
				if err != nil || names == nil || len(names) != 0 {
					t.Fatalf("empty %v %v", names, err)
				}
			} else {
				if err == nil || names != nil || strings.Contains(err.Error(), "fixture-key") {
					t.Fatalf("failure %v %v", names, err)
				}
			}
		})
	}
}

func TestGoogleErrorsAreSafeAndCancellationReachesTransport(t *testing.T) {
	started := make(chan struct{}, 1)
	cancelled := make(chan struct{}, 1)
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.Contains(r.URL.Path, "stream") {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(200)
			w.(http.Flusher).Flush()
			started <- struct{}{}
			<-r.Context().Done()
			cancelled <- struct{}{}
			return
		}
		w.WriteHeader(401)
		fmt.Fprint(w, `{"error":{"code":401,"message":"fixture-key private upstream detail"}}`)
	}))
	defer server.Close()
	g := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
	name, message, api := googleTestConfig()
	if _, err := g.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: message}}, api, nil, nil); err == nil || strings.Contains(err.Error(), "fixture-key") || !strings.Contains(err.Error(), "401") {
		t.Fatalf("unsafe error %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	api.Context = ctx
	done := make(chan error, 1)
	go func() {
		done <- g.ChatStreamlyWithSender(ctx, name, []Message{{Role: "user", Content: message}}, api, nil, nil, func(*string, *string) error { return nil })
	}()
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("SDK stream not started")
	}
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("cancel error %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("SDK stream did not cancel")
	}
	select {
	case <-cancelled:
	case <-time.After(5 * time.Second):
		t.Fatal("provider request not cancelled")
	}
}

func TestGoogleValidationAndUnsupportedCapabilities(t *testing.T) {
	g := NewGoogleModel(map[string]string{"default": "http://127.0.0.1:1"}, URLSuffix{})
	name, message, api := googleTestConfig()
	blank := "  "
	for _, config := range []*APIConfig{nil, {}, {APIKey: &blank}} {
		if _, err := discoveredModelNames(g.ListModels(t.Context(), config)); err == nil {
			t.Fatal("missing key accepted")
		}
	}
	if _, err := g.ChatWithMessages(t.Context(), "", []Message{{Role: "user", Content: message}}, api, nil, nil); err == nil {
		t.Fatal("empty model accepted")
	}
	if _, err := g.ChatWithMessages(t.Context(), name, nil, api, nil, nil); err == nil {
		t.Fatal("empty history accepted")
	}
	if err := g.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: message}}, api, nil, nil, nil); err == nil {
		t.Fatal("nil sender accepted")
	}
	if values, err := g.Balance(t.Context(), api); err == nil || values != nil {
		t.Fatal("unsupported balance succeeded")
	}
}

func TestGoogleChatWithMessagesPreservesRolesAndSystemInstruction(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Contents          []struct{ Role string }
			SystemInstruction struct{ Parts []struct{ Text string } }
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		if len(body.Contents) != 2 || body.Contents[0].Role != "user" || body.Contents[1].Role != "model" || body.SystemInstruction.Parts[0].Text != "rules" {
			t.Errorf("history %#v", body)
		}
		fmt.Fprint(w, `{"candidates":[{"content":{"parts":[{"text":"reply"}]}}]}`)
	}))
	defer server.Close()
	g := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
	_, _, api := googleTestConfig()
	reply, err := g.ChatWithMessages(t.Context(), "gemini-test", []Message{{Role: "system", Content: "rules"}, {Role: "user", Content: "hello"}, {Role: "assistant", Content: "old"}}, api, nil, nil)
	if err != nil || reply == nil || reply.Answer == nil || *reply.Answer != "reply" {
		t.Fatalf("reply %v %v", reply, err)
	}
}

func TestGoogleBaseURLRegionAndFallback(t *testing.T) {
	for _, region := range []string{"regional", "", "missing"} {
		t.Run(region, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, `{"models":[]}`) }))
			defer server.Close()
			urls := map[string]string{"default": server.URL}
			if region == "regional" {
				urls[region] = server.URL
				urls["default"] = "http://127.0.0.1:1"
			}
			if region == "" {
				urls[""] = server.URL
				urls["default"] = "http://127.0.0.1:1"
			}
			g := NewGoogleModel(urls, URLSuffix{})
			_, _, api := googleTestConfig()
			api.Region = &region
			if err := g.CheckConnection(t.Context(), api); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestGoogleHistorySenderPreservesRolesAndContext(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1beta/models/gemini-test:streamGenerateContent" || r.URL.Query().Get("alt") != "sse" {
			t.Errorf("history stream URL %s", r.URL)
		}
		var body struct {
			Contents          []struct{ Role string }
			SystemInstruction struct{ Parts []struct{ Text string } }
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		if len(body.Contents) != 3 || body.Contents[0].Role != "user" || body.Contents[1].Role != "model" || body.Contents[2].Role != "user" || body.SystemInstruction.Parts[0].Text != "rules" {
			t.Errorf("history %#v", body)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "data: {\"candidates\":[{\"finishReason\":\"STOP\",\"content\":{\"parts\":[{\"text\":\"reply\"}]}}]}\n\n")
	}))
	defer server.Close()
	model := NewGoogleModel(map[string]string{"default": "http://127.0.0.1:1", "fixture": server.URL}, URLSuffix{})
	_, _, api := googleTestConfig()
	region := "fixture"
	api.Region = &region
	history := []Message{{Role: "system", Content: "rules"}, {Role: "user", Content: "old"}, {Role: "assistant", Content: "previous"}, {Role: "user", Content: "question"}}
	var frames []string
	err := model.ChatStreamlyWithSender(t.Context(), "gemini-test", history, api, nil, nil, func(content, reason *string) error {
		if content != nil {
			frames = append(frames, *content)
		}
		return nil
	})
	if err != nil || !reflect.DeepEqual(frames, []string{"reply", "[DONE]"}) {
		t.Fatalf("history frames=%v err=%v", frames, err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	api.Context = ctx
	if _, err := model.ChatWithMessages(ctx, "gemini-test", history, api, nil, nil); !errors.Is(err, context.Canceled) {
		t.Fatalf("history cancellation=%v", err)
	}
	if err := model.ChatStreamlyWithSender(ctx, "gemini-test", history, api, nil, nil, func(*string, *string) error { return nil }); !errors.Is(err, context.Canceled) {
		t.Fatalf("history stream cancellation=%v", err)
	}
}

func TestGoogleMultimodalStreamAndTruncation(t *testing.T) {
	for _, complete := range []bool{false, true} {
		server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
			contents := body["contents"].([]any)
			if len(contents) != 2 || contents[0].(map[string]any)["role"] != "model" {
				t.Error("roles lost")
			}
			parts := contents[1].(map[string]any)["parts"].([]any)
			if len(parts) != 2 || parts[1].(map[string]any)["fileData"].(map[string]any)["fileUri"] != "https://example.com/a.png" {
				t.Error("image lost")
			}
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, `data: {"candidates":[{"content":{"parts":[{"text":"answer"}]}}]}`+"\n\n")
			if complete {
				fmt.Fprint(w, `data: {"candidates":[{"finishReason":"STOP"}]}`+"\n\n")
			}
		}))
		g := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
		_, _, api := googleTestConfig()
		done := false
		err := g.ChatStreamlyWithSender(t.Context(), "gemini-test", multimodalFixture(), api, nil, nil, func(c, r *string) error {
			if c != nil && *c == "[DONE]" {
				done = true
			}
			return nil
		})
		if (err == nil) != complete || done != complete {
			t.Errorf("complete=%v done=%v error=%v", complete, done, err)
		}
		server.Close()
	}
}

func TestGoogleSystemInstructionsAndTokenRange(t *testing.T) {
	messages := []Message{
		{Role: "system", Content: "one"},
		{Role: "user", Content: "question"},
		{Role: "system", Content: []any{map[string]any{"type": "text", "text": "two"}}},
		{Role: "assistant", Content: "answer"},
	}
	for _, n := range []int{0, 42, math.MaxInt32} {
		contents, cfg, err := googleHistory(messages, &ChatConfig{MaxTokens: &n})
		if err != nil {
			t.Fatal(err)
		}
		if len(contents) != 2 || contents[0].Role != "user" || contents[1].Role != "model" || cfg.SystemInstruction == nil ||
			len(cfg.SystemInstruction.Parts) != 2 || cfg.SystemInstruction.Parts[0].Text != "one" || cfg.SystemInstruction.Parts[1].Text != "two" || int(cfg.MaxOutputTokens) != n {
			t.Fatal("Google generation changed instruction order, roles or token budget")
		}
	}
	if _, cfg, err := googleHistory(messages[1:2], nil); err != nil || cfg.SystemInstruction != nil {
		t.Fatal("unexpected instruction without system message")
	}
	if _, _, err := googleHistory(messages[:1], nil); err == nil {
		t.Fatal("accepted system-only history")
	}
	for _, n := range []int{-1, math.MaxInt32 + 1} {
		if _, _, err := googleHistory(messages, &ChatConfig{MaxTokens: &n}); err == nil {
			t.Errorf("accepted max_tokens %d", n)
		}
	}
}

func TestGoogleUsageIncludesToolInputAndThoughts(t *testing.T) {
	m := &genai.GenerateContentResponseUsageMetadata{PromptTokenCount: 10, ToolUsePromptTokenCount: 5, CandidatesTokenCount: 4, ThoughtsTokenCount: 1, TotalTokenCount: 21}
	for _, n := range []int32{21, 0} {
		m.TotalTokenCount = n
		got, err := googleChatUsage(m)
		if err != nil || got == nil || got.PromptTokens != 15 || got.CompletionTokens != 5 || got.TotalTokens != max(20, int(n)) {
			t.Fatal(got, err)
		}
	}
	if got, err := googleChatUsage(&genai.GenerateContentResponseUsageMetadata{ToolUsePromptTokenCount: 7}); err != nil || got == nil || got.PromptTokens != 7 || got.TotalTokens != 7 {
		t.Fatal(got, err)
	}
	m.ToolUsePromptTokenCount = -1
	if _, err := googleChatUsage(m); err == nil {
		t.Fatal("negative tool input accepted")
	}
}

func TestGoogleDiscoveryUsesCallableIDsAndBoundCatalog(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/v1beta/models" || r.Header.Get("x-goog-api-key") != "fixture-key" || strings.Contains(r.URL.RawQuery, "fixture-key") || r.Header.Get("Authorization") != "" {
			t.Error("unexpected discovery target or authentication")
		}
		if token := r.URL.Query().Get("pageToken"); token == "" {
			fmt.Fprint(w, `{"models":[
             {"name":"models/chat-a","displayName":"Shared","supportedGenerationMethods":["countTokens","generateContent"],"inputTokenLimit":512},
             {"name":"models/private-video","supportedGenerationMethods":["predictLongRunning"]},
             {"name":"models/image","supportedGenerationMethods":["predict"]},
             {"name":"models/unknown","supportedGenerationMethods":[]},
             {"name":"models/known","supportedGenerationMethods":[]}
           ],"nextPageToken":"page+two"}`)
		} else if token == "page+two" {
			fmt.Fprint(w, `{"models":[
              {"name":"models/chat-a","supportedGenerationMethods":["generateContent"],"inputTokenLimit":512},
              {"name":"models/embed-b","displayName":"Shared","supportedGenerationMethods":["batchEmbedContents"],"inputTokenLimit":4096},
              {"name":"models/new-chat","displayName":"New","supportedGenerationMethods":["generateContent"]},
              {"name":"models/cross","supportedGenerationMethods":["generateContent"]},
              {"name":"models/unsupported","supportedGenerationMethods":["generateContent"]}
            ]}`)
		} else {
			t.Error("unexpected page token")
		}
	}))
	defer server.Close()
	_, _, api := googleTestConfig()
	api.Catalog = &ProviderManager{Providers: []Provider{{Name: "Gemini", Models: []*Model{
		{Name: "chat-a", ModelTypes: []string{"chat", "vision"}, MaxTokens: 8192},
		{Name: "known", ModelTypes: []string{"embedding"}},
		{Name: "cross", ModelTypes: []string{"embedding"}},
		{Name: "unsupported", ModelTypes: []string{"video_generation"}},
	}}}}
	driver := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
	rows, err := driver.ListModels(t.Context(), api)
	if err != nil || len(rows) != 4 {
		t.Fatal("inventory", rows, err)
	}
	for i, want := range []struct {
		name  string
		types []string
		limit int
	}{{"chat-a", []string{"chat", "vision"}, 8192}, {"known", []string{"embedding"}, 0}, {"embed-b", []string{"embedding"}, 4096}, {"new-chat", []string{"chat"}, 0}} {
		row := rows[i]
		if row.Name != want.name || !reflect.DeepEqual(row.ModelTypes, want.types) || want.limit > 0 && (row.MaxTokens == nil || *row.MaxTokens != want.limit) {
			t.Fatal(i, row)
		}
	}
}

func TestGoogleDiscoveryInvalidPageDoesNotReturnPartialInventory(t *testing.T) {
	for _, bad := range []string{`{"models":[{"displayName":"not an ID"}]}`, `{"models":[{"name":"models/"}]}`, `{"models":[{"name":"models/models/m"}]}`, `{"models":[{"name":"models/fixture-key"}]}`, `{"models":[{"name":"models/b","supportedGenerationMethods":"generateContent"}]}`, `{"models":[],"nextPageToken":true}`, `{"models":[{"name":"models/a","supportedGenerationMethods":["embedContent"]}]}`} {
		t.Run(bad, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Query().Get("pageToken") == "" {
					fmt.Fprint(w, `{"models":[{"name":"models/a","supportedGenerationMethods":["generateContent"]}],"nextPageToken":"next"}`)
					return
				}
				fmt.Fprint(w, bad)
			}))
			defer server.Close()
			_, _, api := googleTestConfig()
			driver := NewGoogleModel(map[string]string{"default": server.URL}, URLSuffix{})
			if rows, err := driver.ListModels(t.Context(), api); err == nil || rows != nil || strings.Contains(err.Error(), "fixture-key") {
				t.Fatal("invalid inventory disclosed", rows, err)
			}
		})
	}
}
