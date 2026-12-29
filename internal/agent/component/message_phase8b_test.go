package component

import (
	"context"
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/agent/audio"
	"multirag/internal/agent/runtime"
)

type memorySaverFunc func(context.Context, MemorySaveRequest) error

func (f memorySaverFunc) Save(ctx context.Context, req MemorySaveRequest) error {
	return f(ctx, req)
}

type messageSynthesizer func(context.Context, audio.SynthesizeRequest) (*audio.SynthesizeResponse, error)

func (f messageSynthesizer) Synthesize(ctx context.Context, req audio.SynthesizeRequest) (*audio.SynthesizeResponse, error) {
	return f(ctx, req)
}

func TestMessage_PersistenceAudioAndSafeDownloads(t *testing.T) {
	state := runtime.NewCanvasState("run", "session")
	state.SetSys("agent_id", "canvas")
	state.SetSys("agent_id", "untrusted")
	state.SetSys("user_id", "actor")
	state.SetSys("query", "question")
	ctx := runtime.WithState(context.Background(), state)
	var saved []MemorySaveRequest
	ctx = WithMemorySaver(ctx, memorySaverFunc(func(_ context.Context, req MemorySaveRequest) error {
		saved = append(saved, req)
		return nil
	}))
	calls := 0
	prev := audio.GetSynthesizer()
	t.Cleanup(func() { audio.SetSynthesizer(prev) })
	audio.SetSynthesizer(messageSynthesizer(func(_ context.Context, req audio.SynthesizeRequest) (*audio.SynthesizeResponse, error) {
		calls++
		if req.Text != "<heading>" || req.Engine != audio.EngineGTTS {
			t.Fatalf("synthesis request=%+v", req)
		}
		return &audio.SynthesizeResponse{Audio: []byte("sample"), MediaType: "audio/mpeg"}, nil
	}))
	node, err := New("Message", map[string]any{"text": "<heading>", "output_format": "html", "memory_save": true,
		"memory_ids": []any{"store"}, "auto_play": true})
	if err != nil {
		t.Fatal(err)
	}
	downloads := map[string]any{
		"good": map[string]any{"doc_id": "doc", "filename": "note.txt", "mime_type": "text/plain", "url": "/api/v1/documents/doc", "content": "private bytes"},
		"bad":  map[string]any{"doc_id": "bad", "filename": "unsafe.txt", "mime_type": "text/plain", "url": "javascript:unsafe"},
	}
	out, err := node.Invoke(ctx, nil, downloads)
	if err != nil {
		t.Fatal(err)
	}
	content := out["content"].(string)
	want := []MemorySaveRequest{{MemoryIDs: []string{"store"}, UserID: "actor", AgentID: "canvas", SessionID: "session", UserInput: "question", AgentResponse: content}}
	if !reflect.DeepEqual(saved, want) || !strings.Contains(content, "&lt;heading&gt;") || strings.Contains(content, "unsafe") {
		t.Fatalf("content=%s saved=%+v", content, saved)
	}
	meta, _ := out["downloads"].([]map[string]any)
	audioOut, _ := out["audio"].(map[string]any)
	if len(meta) != 1 || meta[0]["doc_id"] != "doc" || meta[0]["content"] != nil || audioOut["media_type"] != "audio/mpeg" || string(audioOut["data_b64"].([]byte)) != "sample" {
		t.Fatalf("outputs=%v", out)
	}
	silent, err := node.Invoke(WithoutMessageAudio(ctx), nil, map[string]any{"output_format": "plain", "auto_play": true})
	if err != nil || silent["content"] != "<heading>" || silent["audio"] != nil || silent["audio_error"] != nil || calls != 1 || len(saved) != 2 {
		t.Fatalf("text-only output=%v calls=%d saves=%d err=%v", silent, calls, len(saved), err)
	}
	out, err = node.Invoke(ctx, nil, map[string]any{"output_format": "plain", "memory_save": false})
	if err != nil || out["content"] != "<heading>" || out["audio"] == nil || calls != 2 || len(saved) != 2 {
		t.Fatalf("override output=%v err=%v", out, err)
	}
}

func TestMessage_StreamDoesNotSimulatePartialSentences(t *testing.T) {
	node, err := New("Message", map[string]any{"text": "First. Second?  Third!", "stream": true})
	if err != nil {
		t.Fatal(err)
	}
	ctx := runtime.WithState(context.Background(), runtime.NewCanvasState("run", "canvas"))
	frames, err := node.Stream(ctx, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	frame, ok := <-frames
	if !ok || frame["content"] != "First. Second?  Third!" || frame["done"] != nil || frame["error"] != nil {
		t.Fatalf("expected one unmodified message, got %v", frame)
	}
	if more, ok := <-frames; ok {
		t.Fatalf("unexpected extra frame: %v", more)
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	stopped, err := node.Stream(cancelled, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if more, ok := <-stopped; ok {
		t.Fatalf("frame after cancellation: %v", more)
	}
}

func TestMessage_RuntimeContentAndDownloadDescriptors(t *testing.T) {
	node, err := NewMessageComponent(map[string]any{"content": []any{"configured"}})
	if err != nil {
		t.Fatal(err)
	}
	state := runtime.NewCanvasState("run", "session")
	state.SetSys("agent_id", "canvas")
	state.SetSys("agent_id", "untrusted")
	ctx := runtime.WithState(context.Background(), state)
	for _, value := range []any{"from upstream", []string{"from upstream"}, []any{"from upstream"}} {
		out, err := node.Invoke(ctx, nil, map[string]any{"content": value})
		if err != nil || out["content"] != "from upstream" {
			t.Fatalf("content: %v, %v", out, err)
		}
	}
	info := map[string]any{"doc_id": "doc", "filename": "report.md", "mime_type": "text/markdown", "size": 42, "download": "/api/v1/agents/attachments/doc/download", "include_download_info_in_content": true, "content": "private bytes", "preview_url": "javascript:unsafe"}
	raw, err := json.Marshal(info)
	if err != nil {
		t.Fatal(err)
	}
	state.SetVar("writer", "download", string(raw))
	state.SetVar("writer", "download_info", info)
	for _, value := range []any{string(raw), "[" + string(raw) + "]", "{{writer@download}}", "{writer@download_info}"} {
		out, err := node.Invoke(ctx, nil, map[string]any{
			"text":  value,
			"files": map[string]any{"nested": []any{map[string]string{"doc_id": "doc", "filename": "alternate", "mime_type": "text/plain", "url": "/api/alternate"}}},
		})
		meta, _ := out["downloads"].([]map[string]any)
		if err != nil || out["content"] != "" || len(meta) != 1 || meta[0]["doc_id"] != "doc" || meta[0]["url"] != info["download"] || meta[0]["content"] != nil || meta[0]["preview_url"] != nil || meta[0]["size"] != 42 {
			t.Fatalf("input=%v output=%v err=%v", value, out, err)
		}
	}
	out, err := node.Invoke(ctx, nil, map[string]any{"content": "Ready {writer@download}now", "files": []any{string(raw)}})
	if err != nil || out["content"] != "Ready now" || len(out["downloads"].([]map[string]any)) != 1 {
		t.Fatalf("%v %v", out, err)
	}
}

func TestMessageForwardedContentRespectsSavedTemplate(t *testing.T) {
	state := runtime.NewCanvasState("run", "session")
	state.SetSys("agent_id", "canvas")
	state.SetSys("agent_id", "untrusted")
	state.SetVar("source", "content", "answer")
	ctx := runtime.WithState(t.Context(), state)
	for text, want := range map[string]string{"": "answer", "prefix: {source@content}": "prefix: answer"} {
		node, err := NewMessageComponent(map[string]any{"text": text})
		if err != nil {
			t.Fatal(err)
		}
		out, err := node.Invoke(ctx, nil, map[string]any{"__cpn_id__": "source", "content": "answer"})
		if err != nil || out["content"] != want {
			t.Fatalf("%q: %v %v", text, out, err)
		}
	}
}

func TestMessageMemorySelection(t *testing.T) {
	for _, tc := range []struct {
		name           string
		params, inputs map[string]any
		actor, user    string
		want           []string
	}{
		{"configured", map[string]any{"memory_ids": []any{"first", "second"}, "user_id": "forged"}, nil, "actor", "actor", []string{"first", "second"}},
		{"literal", map[string]any{"memory_ids": []string{"first"}, "user_id": "external"}, nil, "", "external", []string{"first"}},
		{"variable", map[string]any{"memory_ids": []any{"first"}, "user_id": "{begin@user_id}"}, nil, "", "resolved", []string{"first"}},
		{"override", map[string]any{"memory_ids": []string{"first"}}, map[string]any{"memory_ids": []any{"second"}}, "actor", "actor", []string{"second"}},
		{"disable", map[string]any{"memory_ids": []string{"first"}, "memory_save": false}, nil, "actor", "", nil},
		{"clear", map[string]any{"memory_ids": []string{"first"}, "memory_save": true}, map[string]any{"memory_ids": []string{}}, "actor", "", nil},
		{"absent", nil, nil, "actor", "", nil},
		{"forwarded", nil, map[string]any{"__cpn_id__": "prev", "memory_ids": []any{"injected"}, "memory_save": true}, "actor", "", nil},
		{"forwarded can't redirect", map[string]any{"memory_ids": []string{"first"}}, map[string]any{"__cpn_id__": "prev", "memory_ids": []string{"other"}, "user_id": "spoof"}, "actor", "actor", []string{"first"}},
		{"invalid", map[string]any{"memory_ids": []any{"first", 5}, "memory_save": true}, nil, "actor", "", nil},
		{"empty id", map[string]any{"memory_ids": []string{"first", " "}, "memory_save": true}, nil, "actor", "", nil},
		{"invalid override", map[string]any{"memory_ids": []string{"first"}, "memory_save": true}, map[string]any{"memory_ids": "wrong"}, "actor", "", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			state := runtime.NewCanvasState("run", "session")
			state.SetSys("agent_id", "canvas")
			state.SetSys("agent_id", "untrusted")
			state.SetSys("user_id", tc.actor)
			state.SetSys("query", "question")
			state.SetVar("begin", "user_id", "resolved")
			ctx := runtime.WithState(t.Context(), state)
			var saved []MemorySaveRequest
			ctx = WithMemorySaver(ctx, memorySaverFunc(func(_ context.Context, req MemorySaveRequest) error {
				saved = append(saved, req)
				return nil
			}))
			if tc.params == nil {
				tc.params = map[string]any{}
			}
			tc.params["text"] = "answer"
			node, err := NewMessageComponent(tc.params)
			if err != nil {
				t.Fatal(err)
			}
			frames, err := node.Stream(ctx, nil, tc.inputs)
			if err != nil {
				t.Fatal(err)
			}
			frame := <-frames
			if _, more := <-frames; more || frame["content"] != "answer" {
				t.Fatalf("unexpected frame: %v", frame)
			}
			var want []MemorySaveRequest
			if tc.want != nil {
				want = []MemorySaveRequest{{MemoryIDs: tc.want, UserID: tc.user, AgentID: "canvas", SessionID: "session", UserInput: "question", AgentResponse: "answer"}}
			}
			if !reflect.DeepEqual(saved, want) {
				t.Fatalf("saves = %+v, want %+v", saved, want)
			}
		})
	}
}

func TestMessageMemoryIdentity(t *testing.T) {
	for _, tc := range []struct {
		name                                 string
		agent, canvas, session               any
		stateSession, wantAgent, wantSession string
	}{
		{"bound", "agent", "canvas", "session", "state", "agent", "session"},
		{"canvas", "  ", "canvas", "", "state", "canvas", "state"},
		{"run", 42, "canvas", " ", "", "canvas", "run"},
		{"no agent", nil, nil, nil, "state", "", "state"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			state := runtime.NewCanvasState("run", tc.stateSession)
			state.SetSys("agent_id", tc.agent)
			state.SetSys("canvas_id", tc.canvas)
			state.SetSys("session_id", tc.session)
			var saved MemorySaveRequest
			ctx := WithMemorySaver(runtime.WithState(t.Context(), state), memorySaverFunc(func(_ context.Context, req MemorySaveRequest) error {
				saved = req
				return nil
			}))
			node, err := NewMessageComponent(map[string]any{"text": "response", "memory_ids": []string{"bank"}})
			if err != nil {
				t.Fatal(err)
			}
			if _, err := node.Invoke(ctx, nil, map[string]any{"agent_id": "foreign", "session_id": "foreign", "canvas_id": "foreign"}); err != nil {
				t.Fatal(err)
			}
			if saved.AgentID != tc.wantAgent || saved.SessionID != tc.wantSession {
				t.Fatalf("agent, session = %q, %q", saved.AgentID, saved.SessionID)
			}
		})
	}
}

func TestMessageAudioUsesVisibleAnswer(t *testing.T) {
	prev := audio.GetSynthesizer()
	t.Cleanup(func() { audio.SetSynthesizer(prev) })
	var calls []string
	audio.SetSynthesizer(messageSynthesizer(func(_ context.Context, r audio.SynthesizeRequest) (*audio.SynthesizeResponse, error) {
		calls = append(calls, r.Text)
		return &audio.SynthesizeResponse{Audio: []byte("sample"), MediaType: "audio/mpeg"}, nil
	}))
	ctx := runtime.WithState(t.Context(), runtime.NewCanvasState("run", "session"))
	for _, answer := range []string{"<b>hello</b><br/>a<b>c", "<b></b><br/>", "<think>private</think>"} {
		node, err := New("Message", map[string]any{"text": answer, "output_format": "plain", "auto_play": true})
		if err != nil {
			t.Fatal(err)
		}
		got, err := node.Invoke(ctx, nil, map[string]any{})
		if err != nil || got["content"] != answer || got["audio_error"] != nil || (got["audio"] != nil) != strings.Contains(answer, "hello") {
			t.Fatal(got, err)
		}
	}
	if !reflect.DeepEqual(calls, []string{"hello a<b>c"}) {
		t.Fatal(calls)
	}
}
