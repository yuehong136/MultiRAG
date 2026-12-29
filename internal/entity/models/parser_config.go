package models

import "encoding/json"

// ParserConfig selects usage extraction after the bounded decoder has
// separated the usage object from the provider's chat envelope.
type ParserConfig struct {
	RequestStreamUsage bool
	ResponseParser     func(json.RawMessage) (*TokenUsage, error)
	StreamParser       func(json.RawMessage) (*TokenUsage, error)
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
	ResponseParser:     extractOpenAIUsage,
	StreamParser:       extractOpenAIStreamUsage,
}
