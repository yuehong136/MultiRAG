package models

// StepFunModel uses the shared OpenAI chat and discovery contracts.
type StepFunModel struct{ *openAIChatDriver }

func NewStepFunModel(baseURL map[string]string, suffix URLSuffix) *StepFunModel {
	driver := newOpenAIChatDriver(baseURL, suffix, "stepfun", stepFunChatBody)
	driver.allowReasoningOnlyReply = true
	return &StepFunModel{driver}
}

func stepFunChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if stream {
		body["stream_options"] = map[string]bool{"include_usage": true}
	}
	if config == nil || config.Temperature == nil {
		delete(body, "temperature")
	}
	return body, nil
}

var _ ModelDriver = (*StepFunModel)(nil)
