package models

import "strings"

// RequiresQwen3Thinking identifies variants that reject non-reasoning requests.
func RequiresQwen3Thinking(name string) bool {
	name = strings.ToLower(name)
	return strings.Contains(name, "qwen3") && (strings.Contains(name, "-preview") || strings.Contains(name, "2.4t-a95b"))
}

// ModelClassFromName derives the family used by inline-reasoning providers.
func ModelClassFromName(name string) string {
	family := strings.ToLower(strings.TrimSpace(name))
	if separator := strings.LastIndex(family, "/"); separator >= 0 {
		family = family[separator+1:]
	}
	if family == "qwen3" || strings.HasPrefix(family, "qwen3-") || strings.HasPrefix(family, "qwen3.") {
		return "qwen3"
	}
	family, _, _ = strings.Cut(family, "-")
	return family
}

func chatModelClass(name string, config *ChatConfig) string {
	if config != nil && config.ModelClass != nil && strings.TrimSpace(*config.ModelClass) != "" {
		return ModelClassFromName(*config.ModelClass)
	}
	return ModelClassFromName(name)
}

func normalizeChatConfig(config *ChatConfig) *ChatConfig {
	local := ChatConfig{}
	if config != nil {
		local = *config
	}
	config = &local
	if config.Effort == nil {
		defaultEffort := "default"
		config.Effort = &defaultEffort
	}
	if config.Verbosity == nil {
		defaultVerbosity := "low"
		config.Verbosity = &defaultVerbosity
	}
	return config
}

// Only providers that declare inline tags and models in this family use this format.
func splitInlineReasoning(family string, content *string) (*string, *string) {
	if family == "qwen3" {
		return extractThinkContent(content)
	}
	return nil, content
}

func extractThinkContent(content *string) (*string, *string) {
	if content == nil {
		return nil, nil
	}
	startTag := "<think>"
	endTag := "</think>"
	startIndex := strings.Index(*content, startTag)
	endIndex := strings.Index(*content, endTag)
	if startIndex == -1 || endIndex == -1 || endIndex <= startIndex {
		return nil, content
	}

	thinking := (*content)[startIndex+len(startTag) : endIndex]
	answer := (*content)[endIndex+len(endTag):]
	thinking = strings.TrimLeft(thinking, "\n")
	answer = strings.TrimLeft(answer, "\n")
	return &thinking, &answer
}
