package service

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"strconv"
	"strings"
	"unicode/utf8"
)

type MetadataConfigRequest struct {
	Metadata        json.RawMessage `json:"metadata"`
	BuiltInMetadata json.RawMessage `json:"built_in_metadata"`
	Enabled         *bool           `json:"enabled"`
}

func ValidateMetadataFields(raw json.RawMessage, schemaAllowed bool) (any, error) {
	var value any
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if decoder.Decode(&value) != nil || value == nil {
		return nil, errors.New("Invalid metadata configuration.")
	}
	if schema, ok := value.(map[string]any); ok && schemaAllowed {
		if len(schema) != 0 {
			kind, present := schema["type"]
			_, properties := schema["properties"].(map[string]any)
			if present && kind != "object" || !properties {
				return nil, errors.New("Metadata schema requires object properties.")
			}
		}
		return schema, nil
	}
	fields, ok := value.([]any)
	if !ok {
		return nil, errors.New("Metadata fields must be an array.")
	}
	for _, item := range fields {
		field, ok := item.(map[string]any)
		if !ok {
			return nil, errors.New("Invalid metadata field.")
		}
		identity := ""
		for _, name := range []string{"key", "name"} {
			if v, present := field[name]; present && v != nil {
				text, ok := v.(string)
				if !ok || strings.TrimSpace(text) == "" || utf8.RuneCountInString(strings.TrimSpace(text)) > 255 {
					return nil, errors.New("Invalid metadata key.")
				}
				text = strings.TrimSpace(text)
				if identity != "" && identity != text {
					return nil, errors.New("Metadata key and name conflict.")
				}
				identity = text
				field[name] = text
			}
		}
		if identity == "" {
			return nil, errors.New("Metadata key is required.")
		}
		kind := ""
		if v := field["type"]; v != nil {
			var ok bool
			kind, ok = v.(string)
			if !ok || (kind != "string" && kind != "list" && kind != "time" && kind != "number") {
				return nil, errors.New("Invalid metadata type.")
			}
		}
		if v := field["description"]; v != nil {
			if _, ok := v.(string); !ok {
				return nil, errors.New("Invalid metadata description.")
			}
		}
		restrict := false
		if v, present := field["restrict_values"]; present {
			var ok bool
			restrict, ok = v.(bool)
			if !ok {
				return nil, errors.New("Invalid metadata restriction.")
			}
		}
		if kind == "list" {
			if v, present := field["items"]; present {
				switch v.(type) {
				case map[string]any, bool:
				default:
					return nil, errors.New("Invalid list item schema.")
				}
			}
		}
		for _, key := range []string{"enum", "examples"} {
			if v := field[key]; v != nil {
				values, ok := v.([]any)
				if !ok {
					return nil, errors.New("Invalid metadata values.")
				}
				for _, v := range values {
					if kind == "number" {
						var number float64
						switch v := v.(type) {
						case float64:
							number = v
						case json.Number:
							var err error
							number, err = strconv.ParseFloat(v.String(), 64)
							if err != nil {
								return nil, errors.New("Metadata values must be finite numbers.")
							}
						case string:
							var err error
							number, err = strconv.ParseFloat(strings.TrimSpace(v), 64)
							if err != nil {
								return nil, errors.New("Metadata values must be finite numbers.")
							}
						default:
							return nil, errors.New("Metadata values must be finite numbers.")
						}
						if math.IsNaN(number) || math.IsInf(number, 0) {
							return nil, errors.New("Metadata values must be finite numbers.")
						}
					} else if _, ok := v.(string); !ok {
						return nil, errors.New("Metadata values must be strings.")
					}
				}
			}
		}
		if restrict && field["enum"] != nil && field["examples"] != nil {
			a, _ := json.Marshal(field["enum"])
			b, _ := json.Marshal(field["examples"])
			if string(a) != string(b) {
				return nil, errors.New("Metadata values conflict.")
			}
		}
	}
	return fields, nil
}
