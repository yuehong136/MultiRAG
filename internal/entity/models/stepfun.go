package models

import "encoding/json"

// StepFunModel uses the shared OpenAI chat and discovery contracts.
type StepFunModel struct{ *openAIChatDriver }

func NewStepFunModel(baseURL map[string]string, suffix URLSuffix) *StepFunModel {
	driver := newOpenAIChatDriver(baseURL, suffix, "stepfun", stepFunChatBody)
	driver.parser = OpenAIParserConfig
	driver.parser.ExtractStreamReasoning = func(content, reasoning *string) *string {
		if reasoning != nil && *reasoning != "" {
			return reasoning
		}
		return content
	}
	// A zero counter is the provider's placeholder for an unreported response.
	driver.parser.ResponseParser = func(raw json.RawMessage) (*TokenUsage, error) {
		counts, err := extractOpenAIUsage(raw)
		if counts != nil && counts.TotalTokens == 0 {
			return nil, err
		}
		return counts, err
	}
	driver.allowReasoningOnlyReply = true
	return &StepFunModel{driver}
}

func stepFunChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if config == nil || config.Temperature == nil {
		delete(body, "temperature")
	}
	return body, nil
}

var _ ModelDriver = (*StepFunModel)(nil)
