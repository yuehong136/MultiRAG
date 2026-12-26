package models

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strings"

	"multirag/internal/common"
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

// OpenAI-compatible adapters allow providers without standard usage metadata.
func extractUsageFromMap(raw json.RawMessage) *TokenUsage {
	var usage replyUsage
	if len(raw) == 0 || json.Unmarshal(raw, &usage) != nil {
		return nil
	}
	counts, _ := usage.counts()
	return counts
}

// Reports are snapshots, not deltas. The run-level accounting path remains
// the single writer of token totals.
func (u *TokenUsage) report(dst *common.ModelUsage) {
	if dst == nil {
		return
	}
	dst.Reported = u != nil
	if u == nil {
		dst.InputTokens, dst.OutputTokens, dst.TotalTokens = 0, 0, 0
		return
	}
	dst.InputTokens, dst.OutputTokens, dst.TotalTokens = u.PromptTokens, u.CompletionTokens, u.TotalTokens
}

func reportReply(dst *common.ModelUsage, response *ChatResponse, err error) {
	var counts *TokenUsage
	if err == nil && response != nil {
		counts = response.Usage
	}
	counts.report(dst)
}

var providerRequestID = regexp.MustCompile(`^[a-zA-Z0-9._:-]{1,128}$`)

func safeRequestID(id string, api *APIConfig) string {
	if !providerRequestID.MatchString(id) {
		return ""
	}
	if api != nil && api.APIKey != nil {
		if key := strings.TrimSpace(*api.APIKey); key != "" && strings.Contains(id, key) {
			return ""
		}
	}
	return id
}

// A completed tool round is one provider request, even when a failed attempt
// was retried. Only provider counts belong in the request snapshot.
func (u *TokenUsage) addRound(dst *common.ModelUsage) {
	if u == nil || dst == nil {
		return
	}
	dst.Reported = true
	dst.InputTokens += u.PromptTokens
	dst.OutputTokens += u.CompletionTokens
	dst.TotalTokens += u.TotalTokens
}
