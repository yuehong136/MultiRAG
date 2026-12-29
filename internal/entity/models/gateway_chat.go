package models

// These gateways share transport and validation, while retaining their own catalogs.
func newGatewayChatDriver(urls map[string]string, suffix URLSuffix, provider string) *openAIChatDriver {
	d := newOpenAIChatDriver(urls, suffix, provider, gatewayChatBody)
	d.parser = OpenAIParserConfig
	d.strictDiscovery, d.strictStream, d.terminalWithoutDelta = true, true, true
	d.rejectNonzeroCode = true
	d.rootFinishReason = true
	return d
}

func gatewayChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	if err := validateStreamConfig(config, stream); err != nil {
		return nil, err
	}
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	delete(body, "reasoning_effort")
	return body, nil
}
