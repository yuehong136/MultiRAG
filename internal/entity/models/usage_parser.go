package models

import (
	"encoding/json"
	"fmt"
)

// Numeric pointers preserve a reported zero. A null/empty object or an object
// containing only unrelated provider metadata is not a usage report.
type replyUsage struct {
	Prompt     *int `json:"prompt_tokens"`
	Completion *int `json:"completion_tokens"`
	Input      *int `json:"input_tokens"`
	Output     *int `json:"output_tokens"`
	Total      *int `json:"total_tokens"`
}

func (u *replyUsage) counts() (*TokenUsage, error) {
	if u == nil {
		return nil, nil
	}
	input, output := u.Prompt, u.Completion
	if input == nil {
		input = u.Input
	}
	if output == nil {
		output = u.Output
	}
	if input == nil && output == nil && u.Total == nil {
		return nil, nil
	}
	var counts TokenUsage
	if input != nil {
		counts.PromptTokens = *input
	}
	if output != nil {
		counts.CompletionTokens = *output
	}
	if u.Total != nil {
		counts.TotalTokens = *u.Total
	}
	if counts.TotalTokens == 0 {
		counts.TotalTokens = counts.PromptTokens + counts.CompletionTokens
	}
	if counts.PromptTokens < 0 || counts.CompletionTokens < 0 || counts.TotalTokens < 0 {
		return nil, fmt.Errorf("invalid token usage")
	}
	return &counts, nil
}

func extractOpenAIUsage(raw json.RawMessage) (*TokenUsage, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	var usage *replyUsage
	if err := json.Unmarshal(raw, &usage); err != nil {
		return nil, fmt.Errorf("invalid token usage")
	}
	return usage.counts()
}

func extractOpenAIStreamUsage(raw json.RawMessage) (*TokenUsage, error) {
	return extractOpenAIUsage(raw)
}

// Some drivers allow unrelated provider metadata in the usage field.
func extractUsageFromMap(raw json.RawMessage) *TokenUsage {
	counts, _ := extractOpenAIUsage(raw)
	return counts
}
