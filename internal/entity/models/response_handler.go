package models

import (
	"io"

	"multirag/internal/common"
)

// HandleNonStreamingResponse validates the complete response before
// publishing any usage or tool calls to the caller.
func HandleNonStreamingResponse(body io.Reader, allowTools bool, cfg ParserConfig) (*ChatResponse, error) {
	decoder := legacyChatDecoder{usageParser: cfg.ResponseParser}
	return decoder.decode(body, allowTools)
}

// HandleStreamingResponse collects the last cumulative snapshot while
// retaining the protocol's existing tool ID and terminal-frame checks.
func HandleStreamingResponse(body io.Reader, api *APIConfig, requireDone bool, sender func(*string, *string) error, config *ChatConfig, usage *common.ModelUsage, cfg ParserConfig) error {
	decoder := cfg.streamDecoder(config)
	return decoder.stream(body, api, requireDone, sender, config, usage)
}

func (cfg ParserConfig) streamDecoder(config *ChatConfig) legacyChatDecoder {
	decoder := legacyChatDecoder{usageParser: cfg.StreamParser, reasoningParser: cfg.ExtractStreamReasoning}
	if config != nil && config.Tools != nil {
		decoder.boundTools = boundToolNames(config.Tools)
	}
	return decoder
}
