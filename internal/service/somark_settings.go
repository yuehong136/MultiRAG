package service

import (
	"encoding/json"
	"maps"
	"net/url"
	"slices"
	"strings"
)

// Only model-owned fields belong in inventory responses. In particular the
// endpoint, credential, and verification state are not writable parser options.
var soMarkFormats = map[string][]string{
	"somark_image_format":   {"url", "base64", "none"},
	"somark_formula_format": {"latex", "mathml", "ascii"},
	"somark_table_format":   {"html", "markdown", "image"},
	"somark_cs_format":      {"image"},
}
var soMarkSwitches = []string{
	"somark_enable_text_cross_page", "somark_enable_table_cross_page",
	"somark_enable_title_level_recognition", "somark_enable_inline_image",
	"somark_enable_table_image", "somark_enable_image_understanding", "somark_keep_header_footer",
}

func validSoMarkOption(key string, value any) bool {
	if choices, ok := soMarkFormats[key]; ok {
		text, ok := value.(string)
		return ok && slices.Contains(choices, text)
	}
	_, ok := value.(bool)
	return ok && slices.Contains(soMarkSwitches, key)
}

type instanceModelOptions struct {
	Tools    *bool `json:"is_tools,omitempty"`
	Thinking *bool `json:"thinking,omitempty"`
	parser   map[string]any
}

func (o *instanceModelOptions) UnmarshalJSON(raw []byte) error {
	fields, err := StrictJSONObject(raw)
	if err != nil {
		return errInvalidModelChange
	}
	var decoded instanceModelOptions
	for name, v := range fields {
		var value any
		if json.Unmarshal(v, &value) != nil {
			return errInvalidModelChange
		}
		switch name {
		case "is_tools", "thinking":
			flag, ok := value.(bool)
			if !ok {
				return errInvalidModelChange
			}
			if name == "thinking" {
				decoded.Thinking = &flag
			} else {
				decoded.Tools = &flag
			}
		default:
			if !validSoMarkOption(name, value) {
				return errInvalidModelChange
			}
			if decoded.parser == nil {
				decoded.parser = make(map[string]any)
			}
			decoded.parser[name] = value
		}
	}
	*o = decoded
	return nil
}

func (o instanceModelOptions) valid(provider string, types []string) bool {
	if provider != "SoMark" {
		return len(o.parser) == 0
	}
	return len(types) == 1 && types[0] == "ocr" && (o.Tools == nil || !*o.Tools) && (o.Thinking == nil || !*o.Thinking)
}

// Read legacy flat or nested instance defaults. Never forward the credential
// envelope as the API key, or expose its contents in the model projection.
func soMarkCredential(raw string) (string, map[string]any, error) {
	options := make(map[string]any)
	if !strings.HasPrefix(strings.TrimSpace(raw), "{") {
		return raw, options, nil
	}
	var fields map[string]any
	if json.Unmarshal([]byte(raw), &fields) != nil {
		return "", options, errInvalidModelChange
	}
	if nested, ok := fields["api_key"].(map[string]any); ok {
		fields = nested
	}
	var key string
	for _, name := range []string{"somark_api_key", "SOMARK_API_KEY", "api_key"} {
		if token, ok := fields[name].(string); ok {
			key = token
			break
		}
	}
	for name, value := range fields {
		lower := strings.ToLower(name)
		if _, preferred := fields[lower]; preferred && name != lower {
			continue
		}
		if slices.Contains(soMarkSwitches, lower) {
			switch v := value.(type) {
			case string:
				switch strings.ToLower(strings.TrimSpace(v)) {
				case "1", "true", "yes", "on":
					value = true
				case "0", "false", "no", "off":
					value = false
				}
			case float64:
				if v == 1 || v == 0 {
					value = v == 1
				}
			}
		}
		if validSoMarkOption(lower, value) {
			options[lower] = value
		}
	}
	return key, options, nil
}

func soMarkModelOptions(raw string) map[string]any {
	var options map[string]any
	if json.Unmarshal([]byte(raw), &options) != nil {
		return nil
	}
	maps.DeleteFunc(options, func(name string, v any) bool { return !validSoMarkOption(name, v) })
	return options
}

// Merge only the declared fields so a partial patch cannot reset other options.
func encodeModelOptions(extra customModelExtra, options map[string]any) ([]byte, error) {
	raw, err := json.Marshal(extra)
	if err != nil || len(options) == 0 {
		return raw, err
	}
	var fields map[string]any
	if err = json.Unmarshal(raw, &fields); err != nil {
		return nil, err
	}
	maps.Copy(fields, options)
	return json.Marshal(fields)
}

func validSoMarkConnection(endpoint, key string, replacement bool) bool {
	target, err := url.Parse(endpoint)
	if err != nil || target.Hostname() == "" || (target.Scheme != "http" && target.Scheme != "https") || target.User != nil || target.RawQuery != "" || target.Fragment != "" {
		return false
	}
	if replacement && (strings.HasPrefix(strings.TrimSpace(key), "{") || strings.HasPrefix(strings.TrimSpace(key), "[")) {
		return false
	}
	host := strings.TrimSuffix(strings.ToLower(target.Hostname()), ".")
	for _, suffix := range []string{"somark.ai", "somark.cn"} {
		if host == suffix || strings.HasSuffix(host, "."+suffix) {
			token, _, err := soMarkCredential(key)
			return err == nil && strings.TrimSpace(token) != ""
		}
	}
	return true
}
