package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestMinimaxFragments(t *testing.T) {
	for raw, want := range map[string]string{
		"开]<]minimax[>[关":                           "开关",
		" ]<]  MiniMAX \n[>[":                       " ",
		"<MiniMax>好[MINIMAX]！":                      "好！",
		"MiniMax helps, miniMax-2 and [mini] stay.": "MiniMax helps, miniMax-2 and [mini] stay.",
		"未完 ]<]minimax":                             "未完 ]<]minimax",
		"</think>正文":                                "</think>正文",
	} {
		if got := minimaxToken.ReplaceAllString(raw, ""); got != want {
			t.Fatalf("whole: got %q want %q", got, want)
		}
		runes := []rune(raw)
		for i := 0; i <= len(runes); i++ {
			for j := i; j <= len(runes); j++ {
				var f minimaxContent
				got := f.feed(string(runes[:i])) + f.feed(string(runes[i:j])) + f.feed(string(runes[j:])) + f.flush()
				if got != want || f.flush() != "" {
					t.Fatalf("split %d/%d: got %q want %q", i, j, got, want)
				}
			}
		}
	}
	var f minimaxContent
	if got := f.feed("正文]<]mi"); got != "正文" {
		t.Fatalf("held visible content: %q", got)
	}
	if got := f.feed("nimax[>[继续"); got != "继续" {
		t.Fatalf("partial token: %q", got)
	}
	if got := f.feed(strings.Repeat("[", 10000)); len(got) < 9984 || len(f.pending) > 16 {
		t.Fatal("unbounded pending punctuation")
	}
	other := (&openAIChatDriver{provider: "openai"}).minimaxFilter()
	if other.feed("]<]minimax[>[") != "]<]minimax[>[" {
		t.Fatal("filtered another provider")
	}
}

func TestMinimaxContentAcrossChatAndToolStreams(t *testing.T) {
	const marker = "]<]minimax[>["
	const source = "MiniMax 好" + marker + "结果[mi"
	const want = "MiniMax 好结果[mi"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct{ Stream bool }
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Error(err)
			return
		}
		if !req.Stream {
			fmt.Fprintf(w, `{"choices":[{"message":{"content":%q,"reasoning_content":%q},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":5,"total_tokens":7}}`, source, marker)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"reasoning_content\":%q}}]}\n\n", marker)
		for _, ch := range source {
			fmt.Fprintf(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":%q}}]}\n\n", string(ch))
		}
		fmt.Fprint(w, `data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":5,"total_tokens":7}}

data: [DONE]

`)
	}))
	defer server.Close()
	driver := NewMinimaxModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "chat"})
	key := "fixture"
	api := &APIConfig{APIKey: &key}
	messages := []Message{{Role: "user", Content: "hi"}}
	for _, tools := range []bool{false, true} {
		cfg := &ChatConfig{collectUsage: true}
		if tools {
			var calls []map[string]interface{}
			cfg.Tools = []any{map[string]any{"type": "function", "function": map[string]any{"name": "find"}}}
			cfg.ToolCallsResult = &calls
		}
		res, err := driver.ChatWithMessages(t.Context(), "minimax-m2.7", messages, api, cfg, nil)
		if err != nil || res.Answer == nil || *res.Answer != want || res.ReasoningContent == nil || *res.ReasoningContent != marker || res.Usage == nil || res.Usage.TotalTokens != 7 {
			t.Fatalf("tools %v chat: %+v, %v", tools, res, err)
		}
		var frames []string
		err = driver.ChatStreamlyWithSender(t.Context(), "minimax-m2.7", messages, api, cfg, nil, minimaxFrameCollector(&frames))
		if err != nil || strings.Join(frames, "") != "reason:"+marker+want+"[DONE]" || cfg.UsageResult == nil || cfg.UsageResult.TotalTokens != 7 {
			t.Fatalf("tools %v stream %+v, %v", tools, frames, err)
		}
	}
}
