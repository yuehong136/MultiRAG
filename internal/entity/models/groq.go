package models

// GroqModel implements the provider's chat and discovery endpoints.
type GroqModel struct{ *openAIChatDriver }

func NewGroqModel(urls map[string]string, suffix URLSuffix) *GroqModel {
	d := newGatewayChatDriver(urls, suffix, "groq")
	d.parser = OpenAIParserConfig
	d.buildBody = groqChatBody
	d.waitForStreamEOF = true // A final usage frame can follow the text finish reason.
	d.httpClient.CheckRedirect = rejectModelRedirect
	return &GroqModel{d}
}

var _ ModelDriver = (*GroqModel)(nil)
