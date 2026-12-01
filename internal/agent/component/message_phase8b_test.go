package component

import (
	"context"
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
	state := runtime.NewCanvasState("run", "canvas")
	state.SetSys("user_id", "actor")
	state.SetSys("query", "question")
	ctx := runtime.WithState(context.Background(), state)
	var saved []MemorySaveRequest
	ctx = WithMemorySaver(ctx, memorySaverFunc(func(_ context.Context, req MemorySaveRequest) error {
		saved = append(saved, req)
		return nil
	}))
	prev := audio.GetSynthesizer()
	t.Cleanup(func() { audio.SetSynthesizer(prev) })
	audio.SetSynthesizer(messageSynthesizer(func(_ context.Context, req audio.SynthesizeRequest) (*audio.SynthesizeResponse, error) {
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
	out, err := node.Invoke(ctx, downloads)
	if err != nil {
		t.Fatal(err)
	}
	content := out["content"].(string)
	want := []MemorySaveRequest{{MemoryIDs: []string{"store"}, UserID: "actor", AgentID: "canvas", SessionID: "run", UserInput: "question", AgentResponse: content}}
	if !reflect.DeepEqual(saved, want) || !strings.Contains(content, "&lt;heading&gt;") || strings.Contains(content, "unsafe") {
		t.Fatalf("content=%s saved=%+v", content, saved)
	}
	meta, _ := out["downloads"].([]map[string]any)
	audioOut, _ := out["audio"].(map[string]any)
	if len(meta) != 1 || meta[0]["doc_id"] != "doc" || meta[0]["content"] != nil || audioOut["media_type"] != "audio/mpeg" || string(audioOut["data_b64"].([]byte)) != "sample" {
		t.Fatalf("outputs=%v", out)
	}
	out, err = node.Invoke(ctx, map[string]any{"output_format": "plain", "memory_save": false})
	if err != nil || out["content"] != "<heading>" || len(saved) != 1 {
		t.Fatalf("override output=%v err=%v", out, err)
	}
}

func TestMessage_StreamReassemblesTextAndCompletes(t *testing.T) {
	node, err := New("Message", map[string]any{"text": "First. Second?  Third!", "stream": true})
	if err != nil {
		t.Fatal(err)
	}
	ctx := runtime.WithState(context.Background(), runtime.NewCanvasState("run", "canvas"))
	frames, err := node.Stream(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	var chunks []string
	var done bool
	for frame := range frames {
		if frame["done"] == true {
			done = true
			continue
		}
		if done || frame["error"] != nil {
			t.Fatalf("unexpected frame=%v", frame)
		}
		chunks = append(chunks, frame["content"].(string))
	}
	if !done || !reflect.DeepEqual(chunks, []string{"First. ", "Second?  ", "Third!"}) {
		t.Fatalf("chunks=%q done=%v", chunks, done)
	}
}
