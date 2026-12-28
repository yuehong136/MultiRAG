package models

import (
	"fmt"
	"multirag/internal/common"
	"net/http"
	"testing"
)

func TestJinaUsageAndMultivector(t *testing.T) {
	replies := make(chan string, 1)
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, <-replies)
	}))
	defer srv.Close()
	m := usageDriver(t, "jina", srv.URL)
	key := &APIConfig{APIKey: stringPtr("fixture")}
	name := "jina-embeddings-v4"
	var u common.ModelUsage
	for _, field := range []string{"reasoning_content", "reasoning"} {
		replies <- `{"choices":[{"message":{"content":"answer","` + field + `":"\nthought"}}],"usage":{"total_tokens":8}}`
		reply, err := m.ChatWithMessages(t.Context(), "jina-vlm", []Message{{Role: "user", Content: "test"}}, key, nil, &u)
		if err != nil || reply == nil || reply.ReasoningContent == nil || *reply.ReasoningContent != "thought" || u.TotalTokens != 8 {
			t.Errorf("invalid reasoning or usage %v %+v", err, reply)
		}
	}
	if err := m.ChatStreamlyWithSender(t.Context(), "jina-vlm", nil, key, nil, &u, nil); err == nil || u.Reported || u.TotalTokens != 0 {
		t.Errorf("plain Jina stream left stale usage %v %+v", err, u)
	}
	for _, row := range []string{`"embedding":[2,4]`, `"embeddings":[[1,3],[3,5]]`} {
		replies <- `{"id":"vectors","data":[{"index":0,` + row + `}],"usage":{"total_tokens":8}}`
		data, err := m.Embed(t.Context(), &name, []string{"question"}, key, nil, &u)
		if err != nil || len(data) != 1 || len(data[0].Embedding) != 2 || data[0].Embedding[0] != 2 || data[0].Embedding[1] != 4 || u.TotalTokens != 8 || u.RequestID != "vectors" {
			t.Fatalf("wrong multivector %v %v %+v", data, err, u)
		}
	}
	for _, row := range []string{`[]`, `[[]]`, `[[null,2]]`, `[[1,2],[3]]`, `[[1e500]]`, `[null]`} {
		replies <- `{"data":[{"index":0,"embeddings":` + row + `}],"usage":{"total_tokens":8}}`
		if _, err := m.Embed(t.Context(), &name, []string{"text"}, key, nil, &u); err == nil || u.Reported || u.RequestID != "" {
			t.Errorf("accepted %s %v %+v", row, err, u)
		}
	}
	replies <- `{"data":[{"index":0,"embeddings":[[1,2]]}]}`
	if _, err := usageDriver(t, "gitee", srv.URL).Embed(t.Context(), &name, []string{"text"}, key, nil, &u); err == nil {
		t.Error("other provider accepted Jina response")
	}
}
