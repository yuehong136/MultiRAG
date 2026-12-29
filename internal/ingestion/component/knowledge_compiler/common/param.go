package common

import (
	"errors"
	"strings"
)

// TemplateMode normalizes the Wiki organization shared by templates and jobs.
func TemplateMode(config map[string]any) (string, error) {
	if _, found := config["plan"]; found {
		return "", errors.New("use Wiki mode instead of plan")
	}
	if config["mode"] == nil {
		return "entity", nil
	}
	if value, ok := config["mode"].(string); ok {
		switch strings.ToLower(strings.TrimSpace(value)) {
		case "", "entity":
			return "entity", nil
		case "topic":
			return "topic", nil
		}
	}
	return "", errors.New("Wiki mode must be entity or topic")
}
