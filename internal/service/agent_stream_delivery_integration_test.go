//go:build integration

package service

import (
	"strings"
	"testing"
)

func TestAgentStreamRepeatedTemplateUsesOneRequest(t *testing.T) {
	const template = "路径\\[{{source@content}}] / {{source@content}}"
	const want = "路径\\[<think>想法</think>甲甲] / 甲甲"
	for _, source := range []string{"Agent", "LLM"} {
		t.Run(source, func(t *testing.T) {
			events := runAgentStreamingModel(t, source, "success", template, want)
			var result strings.Builder
			var endings, finished int
			for _, event := range events {
				switch event.Event {
				case "message":
					result.WriteString(AgentMessageText(event.Data))
				case "message_end":
					endings++
				case "workflow_finished":
					finished++
					if event.Data["outputs"] != want {
						t.Fatalf("unexpected final output %v", event.Data["outputs"])
					}
				}
			}
			if result.String() != want || endings != 1 || finished != 1 {
				t.Fatalf("unexpected stream %q, message ends %d, completions %d", result.String(), endings, finished)
			}
		})
	}
}
