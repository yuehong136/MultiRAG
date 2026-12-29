package service

import (
	"encoding/json"
	"maps"
	"strings"

	"multirag/internal/entity"
)

var searchParameters = [...]struct {
	key                string
	fallback, min, max float64
}{
	{"temperature", 0.1, 0, 2},
	{"top_p", 0.3, 0, 1},
	{"frequency_penalty", 0.7, -2, 2},
	{"presence_penalty", 0.4, -2, 2},
}

func searchOptions(value any) map[string]any {
	if typed, ok := value.(entity.JSONMap); ok {
		return typed
	}
	settings, _ := value.(map[string]any)
	return settings
}

// searchSettings validates a partial edit without erasing disabled values or
// writing defaults back into the search that was loaded for a request.
func searchSettings(raw, previous any) (map[string]any, error) {
	patch := searchOptions(raw)
	if patch == nil {
		return nil, ErrSearchbotArgument
	}
	settings := make(map[string]any, len(patch)+len(searchParameters)*2)
	maps.Copy(settings, searchOptions(previous))
	maps.Copy(settings, patch)
	data, err := json.Marshal(settings)
	if err != nil {
		return nil, ErrSearchbotArgument
	}
	var parsed struct {
		MaxTokens   *int      `json:"max_tokens"`
		Vision      *bool     `json:"vision"`
		Thinking    *bool     `json:"thinking"`
		Stream      *bool     `json:"stream"`
		DoSample    *bool     `json:"do_sample"`
		Stop        *[]string `json:"stop"`
		Effort      *string   `json:"reasoning_effort"`
		EffortAlias *string   `json:"effort"`
		Verbosity   *string   `json:"verbosity"`
	}
	if err := json.Unmarshal(data, &parsed); err != nil || parsed.MaxTokens != nil && *parsed.MaxTokens < 0 {
		return nil, ErrSearchbotArgument
	}

	var values map[string]any
	if err := json.Unmarshal(data, &values); err != nil {
		return nil, ErrSearchbotArgument
	}
	for _, param := range searchParameters {
		flag := param.key + "_enabled"
		if _, ok := settings[flag]; !ok {
			settings[flag] = true
		} else if _, ok := settings[flag].(bool); !ok {
			return nil, ErrSearchbotArgument
		}
		if values[param.key] == nil {
			settings[param.key] = param.fallback
		} else if value, ok := values[param.key].(float64); !ok || value < param.min || value > param.max {
			return nil, ErrSearchbotArgument
		} else {
			settings[param.key] = value
		}
	}
	return settings, nil
}

func relatedQuestionsConfig(config entity.JSONMap) (map[string]any, error) {
	raw, ok := config["llm_setting"]
	if !ok {
		raw = map[string]any{}
	}
	options, err := searchSettings(raw, nil)
	if err != nil {
		return nil, err
	}
	for _, param := range searchParameters {
		if options[param.key+"_enabled"] == false {
			options[param.key] = param.fallback
		}
	}
	for key, value := range options {
		if key == "parameter" || strings.HasSuffix(key, "_enabled") || value == nil {
			delete(options, key)
		}
	}
	return options, nil
}
