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
		key := strings.TrimSpace(*api.APIKey)
		if key != "" && strings.Contains(id, key) {
			return ""
		}
		if strings.HasPrefix(key, "{") {
			var envelope map[string]any
			if json.Unmarshal([]byte(key), &envelope) != nil {
				return ""
			}
			for _, field := range []string{"api_key", "ark_api_key", "secret_key", "access_key", "token", "voice_id"} {
				if value, ok := envelope[field].(string); ok && value != "" && strings.Contains(id, value) {
					return ""
				}
			}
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

// Providers may send either an OpenAI id or a native request_id. Metadata
// never replaces an otherwise valid answer, and it is not part of the reply.
type wireUsage struct {
	ID        json.RawMessage `json:"id"`
	RequestID json.RawMessage `json:"request_id"`
	Usage     json.RawMessage `json:"usage"`
}

func (w wireUsage) id() string {
	var id string
	for _, raw := range []json.RawMessage{w.RequestID, w.ID} {
		if len(raw) > 0 && json.Unmarshal(raw, &id) == nil && id != "" {
			return id
		}
	}
	return ""
}

// Preserve request ownership and the caller's classification when a usage
// receiver is reused. Only a complete, successful response can fill it in.
func startUsage(dst *common.ModelUsage, kind string) {
	if dst == nil {
		return
	}
	if dst.Type == "" {
		dst.Type = kind
	}
	dst.RequestID = ""
	(*TokenUsage)(nil).report(dst)
}

func reportChatUsage(dst *common.ModelUsage, api *APIConfig, reply *ChatResponse, err error) {
	if dst == nil {
		return
	}
	startUsage(dst, "chat")
	if err == nil && reply != nil {
		dst.RequestID = safeRequestID(reply.requestID, api)
		reply.Usage.report(dst)
	}
}

// Streaming frames carry cumulative snapshots. Remember metadata across
// empty terminal deltas and publish it only after the consumer accepts DONE.
type chatStreamUsage struct {
	id     string
	counts *TokenUsage
}

func (s *chatStreamUsage) accept(w wireUsage) {
	if id := w.id(); id != "" {
		s.id = id
	}
	if u := extractUsageFromMap(w.Usage); u != nil {
		s.counts = u
	}
}

func (s *chatStreamUsage) finish(api *APIConfig, config *ChatConfig, dst *common.ModelUsage, sender func(*string, *string) error) error {
	if err := requestContext(api).Err(); err != nil {
		return err
	}
	if err := finishUsageStream(config, s.counts, dst, sender); err != nil {
		return err
	}
	if dst != nil {
		dst.RequestID = safeRequestID(s.id, api)
	}
	return nil
}
