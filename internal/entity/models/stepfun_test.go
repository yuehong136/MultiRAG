package models

import (
	"fmt"
	"net/http"
	"testing"
)

func TestStepFunEndpoints(t *testing.T) {
	expected := make(chan string, 1)
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != <-expected || r.Header.Get("Authorization") != "Bearer local" {
			t.Error("unexpected StepFun destination or credential")
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}]}`)
	}))
	defer server.Close()
	driver := NewStepFunModel(map[string]string{"default": server.URL + "/global/v1", "china": server.URL + "/cn/v1", "plan": server.URL + "/step_plan/v1"}, URLSuffix{Chat: "chat/completions"})
	for region, path := range map[string]string{"": "global", "default": "global", "china": "cn", "plan": "step_plan"} {
		expected <- "/" + path + "/v1/chat/completions"
		result, err := driver.ChatWithMessages(t.Context(), "step-3.5-flash", []Message{{Role: "user", Content: "hello"}}, &APIConfig{APIKey: stringPtr("local"), Region: &region}, nil, nil)
		if err != nil || result == nil {
			t.Fatalf("%q: %v", region, err)
		}
	}
	expected <- "never"
	if _, err := driver.ChatWithMessages(t.Context(), "step-3.5-flash", nil, &APIConfig{APIKey: stringPtr("local"), Region: stringPtr("invalid")}, nil, nil); err == nil || len(expected) != 1 {
		t.Fatal("unknown region was sent")
	}
}
