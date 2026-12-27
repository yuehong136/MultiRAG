package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

func TestVolcEngineChatAndDiscovery(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer key" {
			t.Error("incorrect credential")
		}
		switch r.URL.Path {
		case "/api/chat":
			var body map[string]interface{}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
			if body["stream"] != false || body["reasoning_effort"] != "medium" || body["thinking"].(map[string]interface{})["type"] != "enabled" {
				t.Errorf("body = %#v", body)
			}
			fmt.Fprint(w, `{"choices":[{"message":{"content":"answer","reasoning_content":"reason"}}]}`)
		case "/api/models":
			fmt.Fprint(w, `{"data":[{"id":"doubao"}]}`)
		case "/api/files":
			fmt.Fprint(w, `{"data":[]}`)
		default:
			t.Errorf("wrong path %s", r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	defer server.Close()
	driver, err := NewModelFactory().CreateModelDriver("VolcEngine", map[string]string{"default": "http://invalid.invalid", "fixture": server.URL + "/api/"}, URLSuffix{Chat: "chat", Models: "models", Files: "files"})
	if err != nil {
		t.Fatal(err)
	}
	key, name, message, region, thinking := `{"ark_api_key":"key","endpoint_id":"ep"}`, "doubao", "question", "fixture", true
	config := &APIConfig{APIKey: &key, Region: &region}
	response, err := driver.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: message}}, config, &ChatConfig{Thinking: &thinking}, nil)
	if err != nil || response == nil || *response.Answer != "answer" || *response.ReasoningContent != "reason" {
		t.Fatalf("response = %#v, %v", response, err)
	}
	names, err := discoveredModelNames(driver.ListModels(t.Context(), config))
	if err != nil || !reflect.DeepEqual(names, []string{"doubao"}) {
		t.Fatalf("models = %v, %v", names, err)
	}
	if err := driver.CheckConnection(t.Context(), config); err != nil {
		t.Fatal(err)
	}
	if _, err := embeddingVectorsForTest(driver.Embed(t.Context(), &name, []string{"q"}, config, nil, nil)); err == nil {
		t.Fatal("unsupported embedding succeeded")
	}
}

func TestVolcEngineStreamContracts(t *testing.T) {
	tests := []struct {
		name, response string
		wantErr        bool
	}{
		{"combined delta", "data: {\"choices\":[{\"delta\":{\"reasoning_content\":\"reason\",\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n", false},
		{"nil config", "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n", false},
		{"empty stream", "data: [DONE]\n\n", true},
		{"truncated stream", "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\n", true},
		{"bad JSON", "data: nope\n\n", true},
		{"business error", "data: {\"error\":{\"message\":\"secret\"}}\n\n", true},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]interface{}
				json.NewDecoder(r.Body).Decode(&body)
				if body["stream"] != true {
					t.Error("stream flag lost")
				}
				fmt.Fprint(w, test.response)
			}))
			defer server.Close()
			driver := NewVolcEngine(map[string]string{"default": server.URL}, URLSuffix{Chat: "chat"})
			key, name, message := "key", "doubao", "question"
			var frames []string
			err := driver.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: message}}, &APIConfig{APIKey: &key}, nil, nil, func(content, reason *string) error {
				if reason != nil {
					frames = append(frames, "reason:"+*reason)
				}
				if content != nil {
					frames = append(frames, *content)
				}
				return nil
			})
			if (err != nil) != test.wantErr {
				t.Fatalf("error = %v", err)
			}
			if test.name == "combined delta" && !reflect.DeepEqual(frames, []string{"reason:reason", "answer", "[DONE]"}) {
				t.Fatalf("frames = %v", frames)
			}
			if test.wantErr && len(frames) > 0 && frames[len(frames)-1] == "[DONE]" {
				t.Fatal("error produced completion frame")
			}
		})
	}
}

func TestVolcEngineValidationSenderErrorAndCancellation(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n")
	}))
	defer server.Close()
	driver := NewVolcEngine(map[string]string{"default": server.URL}, URLSuffix{Chat: "chat"})
	key, name, message := "key", "doubao", "question"
	failure := errors.New("sender failed")
	err := driver.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: message}}, &APIConfig{APIKey: &key}, nil, nil, func(*string, *string) error { return failure })
	if !errors.Is(err, failure) {
		t.Fatalf("error = %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	err = driver.ChatStreamlyWithSender(ctx, name, []Message{{Role: "user", Content: message}}, &APIConfig{APIKey: &key, Context: ctx}, nil, nil, func(*string, *string) error { return nil })
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel error = %v", err)
	}
	if _, err := driver.ChatWithMessages(t.Context(), "", []Message{{Role: "user", Content: message}}, &APIConfig{APIKey: &key}, nil, nil); err == nil {
		t.Fatal("empty model name accepted")
	}
	if _, err := driver.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: message}}, nil, nil, nil); err == nil {
		t.Fatal("missing key accepted")
	}
	if _, err := volcEngineBody(name, []Message{{Role: "user", Content: message}}, &ChatConfig{Thinking: func() *bool { v := true; return &v }(), Effort: func() *string { v := "invalid"; return &v }()}, false); err == nil {
		t.Fatal("invalid effort accepted")
	}
}

func TestVolcEngineLargeStreamDelta(t *testing.T) {
	answer := strings.Repeat("a", 100000)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, "data: {\"choices\":[{\"delta\":{\"content\":%q}}]}\n\ndata: [DONE]\n\n", answer)
	}))
	defer server.Close()
	driver := NewVolcEngine(map[string]string{"default": server.URL}, URLSuffix{Chat: "chat"})
	key, name, message := "key", "doubao", "q"
	var got string
	err := driver.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: message}}, &APIConfig{APIKey: &key}, nil, nil, func(content, reason *string) error {
		if content != nil && *content != "[DONE]" {
			got += *content
		}
		return nil
	})
	if err != nil || got != answer {
		t.Fatalf("large delta: len=%d error=%v", len(got), err)
	}
	if _, err := driver.ChatWithMessages(t.Context(), name, nil, &APIConfig{APIKey: &key}, nil, nil); err == nil {
		t.Fatal("empty messages accepted")
	}
}

func TestVolcEngineEffortMapping(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, test := range []struct{ effort, mode, mapped string }{
			{"", "enabled", "medium"}, {"auto", "enabled", "medium"}, {"default", "enabled", "medium"},
			{"none", "disabled", "minimal"}, {"minimal", "disabled", "minimal"},
			{"low", "enabled", "low"}, {"medium", "enabled", "medium"}, {"high", "enabled", "high"}, {"xhigh", "enabled", "xhigh"},
		} {
			thinking := true
			config := &ChatConfig{Thinking: &thinking}
			if test.effort != "" {
				config.Effort = &test.effort
			}
			body, err := volcEngineBody("doubao", []Message{{Role: "user", Content: "q"}}, config, stream)
			if err != nil || body["thinking"].(map[string]string)["type"] != test.mode || body["reasoning_effort"] != test.mapped {
				t.Fatalf("effort %q: %v, %v", test.effort, body, err)
			}
		}
		thinking := false
		body, err := volcEngineBody("doubao", []Message{{Role: "user", Content: "q"}}, &ChatConfig{Thinking: &thinking}, stream)
		if err != nil || body["thinking"].(map[string]string)["type"] != "disabled" || body["reasoning_effort"] != nil {
			t.Fatalf("disabled: %v %v", body, err)
		}
	}
}

func TestVolcEngineCredentialRoutes(t *testing.T) {
	for _, tc := range []struct{ name, stored, chatModel string }{
		{"raw", "ark-fixture", "discovered"},
		{"web", `{"api_key":"ark-fixture","endpoint_id":"ep-web"}`, "ep-web"},
		{"legacy", `{"ark_api_key":"ark-fixture","ep_id":"ep-older"}`, "ep-older"},
		{"both", `{"ark_api_key":"ark-fixture","api_key":"ark-fixture","ep_id":"ep-both","endpoint_id":"ep-both"}`, "ep-both"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var seen atomic.Int32
			peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer ark-fixture" {
					t.Error("expected a single raw bearer key")
				}
				seen.Add(1)
				if r.Method == http.MethodGet {
					switch r.URL.Path {
					case "/regional/models":
						fmt.Fprint(w, `{"data":[{"id":"discovered","owned_by":"vendor"}]}`)
					case "/regional/files":
						fmt.Fprint(w, `{"data":[]}`)
					default:
						t.Error("unexpected GET", r.URL.Path)
					}
					return
				}
				var req struct {
					Model  string
					Stream bool
				}
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					t.Error(err)
					return
				}
				switch r.URL.Path {
				case "/regional/chat":
					if req.Model != tc.chatModel {
						t.Error("wrong chat endpoint", req.Model)
					}
					if req.Stream {
						fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"yes\"}}]}\n\ndata: [DONE]\n\n")
					} else {
						fmt.Fprint(w, `{"choices":[{"message":{"content":"yes"}}]}`)
					}
				case "/regional/embedding":
					if req.Model != "embed" {
						t.Error("chat endpoint overrode embedding")
					}
					fmt.Fprint(w, `{"data":{"embedding":[0,1]}}`)
				default:
					t.Error("unexpected POST", r.URL.Path)
				}
			}))
			d := NewVolcEngine(map[string]string{"beijing": peer.URL + "/regional/"}, URLSuffix{Models: "models", Files: "files", Chat: "chat", Embedding: "embedding"})
			original := tc.stored
			api := &APIConfig{APIKey: &tc.stored, Region: stringPtr("beijing")}
			if err := d.CheckConnection(t.Context(), api); err != nil {
				t.Fatal(err)
			}
			rows, err := d.ListModels(t.Context(), api)
			if err != nil || len(rows) != 1 || rows[0].Name != "discovered" || !reflect.DeepEqual(rows[0].ModelTypes, []string{"chat"}) {
				t.Fatal(rows, err)
			}
			input := []Message{{Role: "user", Content: "question"}}
			reply, err := d.ChatWithMessages(t.Context(), rows[0].Name, input, api, nil, nil)
			if err != nil || *reply.Answer != "yes" {
				t.Fatal(reply, err)
			}
			var deltas []string
			err = d.ChatStreamlyWithSender(t.Context(), rows[0].Name, input, api, nil, nil, func(content, reason *string) error {
				if content != nil {
					deltas = append(deltas, *content)
				}
				return nil
			})
			if err != nil || !reflect.DeepEqual(deltas, []string{"yes", "[DONE]"}) {
				t.Fatal(deltas, err)
			}
			if values, err := d.Embed(t.Context(), stringPtr("embed"), []string{"hello"}, api, nil, nil); err != nil || len(values) != 1 {
				t.Fatal(err)
			}
			if seen.Load() != 5 || tc.stored != original {
				t.Fatal("requests or shared API key changed")
			}
		})
	}
}

func TestVolcEngineInvalidEnvelopeDoesNotReachNetwork(t *testing.T) {
	var seen atomic.Int32
	peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { seen.Add(1); w.WriteHeader(400) }))
	d := NewVolcEngine(map[string]string{"default": peer.URL}, URLSuffix{Models: "models", Files: "files", Chat: "chat", Embedding: "embedding"})
	for _, raw := range []string{
		"", " key ", "line\r\nsecret", "[]", "null", `"secret"`, `{"api_key":`, `{"endpoint_id":"key"}`,
		`{"api_key":"secret","ark_api_key":"other"}`, `{"api_key":"secret","api_key":"duplicate"}`,
		`{"api_key":"secret","ep_id":"first","endpoint_id":"other"}`, `{"api_key":"secret","endpoint_id":""}`,
		`{"api_key":"secret","ep_id":false}`, `{"api_key":["secret"]}`, `{"api_key":"secret","ark_api_key":null}`,
		`{"api_key":"secret"}{ }`, `{"api_key":"secret\nmore"}`,
	} {
		api := &APIConfig{APIKey: &raw}
		if rows, err := d.ListModels(t.Context(), api); err == nil || rows != nil || strings.Contains(err.Error(), "secret") {
			t.Fatalf("invalid or unsafe result %v", err)
		}
	}
	if seen.Load() != 0 {
		t.Fatal("bad credential reached provider")
	}
}
