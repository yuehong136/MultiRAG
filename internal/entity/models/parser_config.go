package models

import "encoding/json"

// ParserConfig selects usage extraction after the bounded decoder has
// separated the usage object from the provider's chat envelope.
type ParserConfig struct {
	ResponseParser func(json.RawMessage) (*TokenUsage, error)
	StreamParser   func(json.RawMessage) (*TokenUsage, error)
}

// OpenAIParserConfig handles cumulative snapshots in both chat formats.
var OpenAIParserConfig = ParserConfig{
	ResponseParser: extractOpenAIUsage,
	StreamParser:   extractOpenAIStreamUsage,
}
