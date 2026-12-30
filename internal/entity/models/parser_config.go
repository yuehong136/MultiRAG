package models

import "encoding/json"

// ParserConfig selects usage and reasoning extraction for one wire protocol.
type ParserConfig struct {
	RequestStreamUsage     bool
	ExtractStreamReasoning func(content, reasoning *string) *string
	ResponseParser         func(json.RawMessage) (*TokenUsage, error)
	StreamParser           func(json.RawMessage) (*TokenUsage, error)
}

// Some providers use the usage field for unrelated metadata. Only drivers
// that explicitly select a parser require its counts to be well formed.
func parseChatUsage(raw json.RawMessage, parse func(json.RawMessage) (*TokenUsage, error)) (*TokenUsage, error) {
	if parse == nil {
		return extractUsageFromMap(raw), nil
	}
	return parse(raw)
}

// OpenAIParserConfig handles cumulative snapshots in both chat formats.
var OpenAIParserConfig = ParserConfig{
	RequestStreamUsage: true,
	ExtractStreamReasoning: func(content, reasoning *string) *string {
		if (content == nil || *content == "") && reasoning != nil {
			return reasoning
		}
		return content
	},
	ResponseParser: extractOpenAIUsage,
	StreamParser:   extractOpenAIStreamUsage,
}

// OpenRouter and Solar place the authoritative explanation in reasoning.
func extractOpenRouterReasoning(content, reasoning *string) *string {
	if reasoning != nil {
		return reasoning
	}
	return content
}

var OpenRouterParserConfig = ParserConfig{
	RequestStreamUsage:     true,
	ExtractStreamReasoning: extractOpenRouterReasoning,
	ResponseParser:         extractOpenAIUsage,
	StreamParser:           extractOpenAIStreamUsage,
}
