package common

import (
	"encoding/json"
	"math"
	"math/big"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

// MetaCondition is a predicate over one metadata field.
type MetaCondition struct {
	Operator string
	Key      string
	Value    interface{}
}

// MetaValueDocs maps each flattened field value to its documents.
type MetaValueDocs map[string][]string

// MetaData is the flattened metadata directory used during retrieval.
type MetaData map[string]MetaValueDocs

// MetaFilterInput groups predicates with their boolean operator.
type MetaFilterInput struct {
	Conditions []MetaCondition
	Logic      string
	invalid    bool
}

// NormalizeOperator translates API aliases to the shared predicate symbols.
func NormalizeOperator(operator string) string {
	switch operator {
	case "is", "==":
		return "="
	case "not is", "!=":
		return "≠"
	case ">=":
		return "≥"
	case "<=":
		return "≤"
	default:
		return operator
	}
}

// ParseAndConvert preserves invalid predicates so a malformed filter cannot
// become an absent filter. Only an absent or explicitly empty list means no filter.
func ParseAndConvert(condition map[string]interface{}) *MetaFilterInput {
	if condition == nil {
		return nil
	}
	input := &MetaFilterInput{Logic: "and"}
	if raw, exists := condition["logic"]; exists {
		var ok bool
		input.Logic, ok = raw.(string)
		input.invalid = !ok
	}
	input.invalid = input.invalid || !ValidMetaConditions(nil, input.Logic)
	raw, exists := condition["conditions"]
	if !exists {
		if input.invalid {
			return input
		}
		return nil
	}
	conditions, ok := raw.([]interface{})
	if !ok {
		input.invalid = true
		return input
	}
	if len(conditions) == 0 && !input.invalid {
		return nil
	}
	for _, rawCondition := range conditions {
		item, ok := rawCondition.(map[string]interface{})
		if !ok {
			input.invalid = true
			continue
		}
		key, keyOK := item["name"].(string)
		operator, operatorOK := item["comparison_operator"].(string)
		if key == "" {
			key, keyOK = item["key"].(string)
		}
		if operator == "" {
			operator, operatorOK = item["operator"].(string)
		}
		input.invalid = input.invalid || !keyOK || !operatorOK
		input.Conditions = append(input.Conditions, MetaCondition{Key: key, Operator: NormalizeOperator(operator), Value: item["value"]})
	}
	return input
}

// ValidMetaConditions validates the entire expression before evaluating AND/OR.
// A malformed exclusion must invalidate an OR expression as well.
func ValidMetaConditions(conditions []MetaCondition, logic string) bool {
	if logic != "" && logic != "and" && logic != "or" {
		return false
	}
	for _, condition := range conditions {
		if strings.TrimSpace(condition.Key) == "" {
			return false
		}
		switch NormalizeOperator(condition.Operator) {
		case "empty", "not empty":
			continue
		case "in", "not in":
			if _, ok := metadataMembership(condition.Value); !ok {
				return false
			}
		case "=", "≠", ">", "<", "≥", "≤", "contains", "not contains", "start with", "end with":
			if _, ok := metadataScalar(condition.Value); !ok {
				return false
			}
		default:
			return false
		}
	}
	return true
}

// MetaFilter is the single matcher for API and model-generated predicates.
// Missing fields never match, including negative and empty predicates.
func MetaFilter(metadata MetaData, input *MetaFilterInput) []string {
	if input == nil {
		return nil
	}
	if input.invalid || !ValidMetaConditions(input.Conditions, input.Logic) {
		return []string{}
	}
	if len(input.Conditions) == 0 {
		return nil
	}
	var matches map[string]struct{}
	for _, condition := range input.Conditions {
		current := make(map[string]struct{})
		operator := NormalizeOperator(condition.Operator)
		var lookup map[string]struct{}
		if operator == "in" || operator == "not in" {
			values, _ := metadataMembership(condition.Value)
			lookup = make(map[string]struct{}, len(values))
			for _, value := range values {
				if operator == "not in" {
					value = strings.ToLower(value)
				}
				lookup[value] = struct{}{}
			}
		}
		for value, documents := range metadata[condition.Key] {
			matched := false
			if lookup != nil {
				if operator == "not in" {
					value = strings.ToLower(value)
				}
				_, matched = lookup[value]
				if operator == "not in" {
					matched = !matched
				}
			} else {
				matched = matchMetadataValue(value, operator, condition.Value)
			}
			if matched {
				for _, document := range documents {
					current[document] = struct{}{}
				}
			}
		}
		if matches == nil {
			matches = current
		} else if input.Logic == "or" {
			for document := range current {
				matches[document] = struct{}{}
			}
		} else {
			for document := range matches {
				if _, exists := current[document]; !exists {
					delete(matches, document)
				}
			}
		}
		if input.Logic != "or" && len(matches) == 0 {
			return []string{}
		}
	}
	result := make([]string, 0, len(matches))
	for document := range matches {
		result = append(result, document)
	}
	sort.Strings(result)
	return result
}

func metadataMembership(value interface{}) ([]string, bool) {
	var values []interface{}
	switch items := value.(type) {
	case string:
		// Existing Go manual filters use comma-separated membership operands.
		for _, item := range strings.Split(items, ",") {
			if item = strings.TrimSpace(item); item != "" {
				values = append(values, item)
			}
		}
	case []interface{}:
		values = items
	case []string:
		for _, item := range items {
			values = append(values, item)
		}
	default:
		return nil, false
	}
	result := make([]string, 0, len(values))
	for _, item := range values {
		text, ok := metadataScalar(item)
		if !ok {
			return nil, false
		}
		result = append(result, text)
	}
	return result, true
}

func metadataScalar(value interface{}) (string, bool) {
	switch scalar := value.(type) {
	case string:
		return scalar, true
	case bool:
		return strconv.FormatBool(scalar), true
	case int:
		return strconv.Itoa(scalar), true
	case int8:
		return strconv.FormatInt(int64(scalar), 10), true
	case int16:
		return strconv.FormatInt(int64(scalar), 10), true
	case int32:
		return strconv.FormatInt(int64(scalar), 10), true
	case int64:
		return strconv.FormatInt(scalar, 10), true
	case uint:
		return strconv.FormatUint(uint64(scalar), 10), true
	case uint8:
		return strconv.FormatUint(uint64(scalar), 10), true
	case uint16:
		return strconv.FormatUint(uint64(scalar), 10), true
	case uint32:
		return strconv.FormatUint(uint64(scalar), 10), true
	case uint64:
		return strconv.FormatUint(scalar, 10), true
	case float32:
		return metadataFloat(float64(scalar), 32)
	case float64:
		return metadataFloat(scalar, 64)
	case json.Number:
		if number, err := scalar.Float64(); err == nil && !math.IsNaN(number) && !math.IsInf(number, 0) {
			return scalar.String(), true
		}
	}
	return "", false
}

func metadataFloat(value float64, bits int) (string, bool) {
	if math.IsNaN(value) || math.IsInf(value, 0) {
		return "", false
	}
	return strconv.FormatFloat(value, 'f', -1, bits), true
}

func matchMetadataValue(value, operator string, operand interface{}) bool {
	if operator == "empty" {
		return value == ""
	}
	if operator == "not empty" {
		return value != ""
	}
	filter, _ := metadataScalar(operand)
	valueLower, filterLower := strings.ToLower(value), strings.ToLower(filter)
	switch operator {
	case "contains":
		return strings.Contains(valueLower, filterLower)
	case "not contains":
		return !strings.Contains(valueLower, filterLower)
	case "start with":
		return strings.HasPrefix(valueLower, filterLower)
	case "end with":
		return strings.HasSuffix(valueLower, filterLower)
	}
	if metadataDate(filter) && !metadataDate(value) {
		return operator == "≠"
	}
	left, leftErr := strconv.ParseFloat(value, 64)
	right, rightErr := strconv.ParseFloat(filter, 64)
	comparison := strings.Compare(valueLower, filterLower)
	if leftErr == nil && rightErr == nil && !math.IsNaN(left) && !math.IsNaN(right) && !math.IsInf(left, 0) && !math.IsInf(right, 0) {
		// Keep large integers and decimal values exact after recognizing a
		// numeric spelling; float64 equality would conflate adjacent integers.
		leftNumber, leftOK := new(big.Rat).SetString(value)
		rightNumber, rightOK := new(big.Rat).SetString(filter)
		if leftOK && rightOK {
			comparison = leftNumber.Cmp(rightNumber)
		}
	}
	switch operator {
	case "=":
		return comparison == 0
	case "≠":
		return comparison != 0
	case ">":
		return comparison > 0
	case "<":
		return comparison < 0
	case "≥":
		return comparison >= 0
	case "≤":
		return comparison <= 0
	}
	return false
}

func metadataDate(value string) bool {
	if len(value) != 10 || value[4] != '-' || value[7] != '-' {
		return false
	}
	for index, character := range value {
		if index != 4 && index != 7 && (character < '0' || character > '9') {
			return false
		}
	}
	return true
}

// MetadataFieldDef describes one auto-metadata field, mirroring the
// {key, type, description, enum} shape stored in parser_config.metadata /
// built_in_metadata and the Python metadata_utils.py field contract.
type MetadataFieldDef struct {
	Key         string   `json:"key"`
	Type        string   `json:"type,omitempty"`
	Description string   `json:"description,omitempty"`
	Enum        []string `json:"enum,omitempty"`
}

// Turn2JSONSchema converts a metadata field list into a JSON-Schema object,
// mirroring Python common/metadata_utils.py::turn2jsonschema /
// metadata_schema. The result is rendered into the auto-metadata extraction
// prompt (rag/prompts/meta_data.md equivalent) so the LLM knows the exact
// keys, descriptions and allowed enum values to extract.
func Turn2JSONSchema(fields []MetadataFieldDef) map[string]any {
	properties := make(map[string]any, len(fields))
	for _, f := range fields {
		if strings.TrimSpace(f.Key) == "" {
			continue
		}
		prop := map[string]any{}
		if f.Description != "" {
			prop["description"] = f.Description
		}
		if len(f.Enum) > 0 {
			prop["enum"] = f.Enum
			prop["type"] = "string"
		} else if f.Type != "" {
			prop["type"] = f.Type
		}
		properties[f.Key] = prop
	}
	if len(properties) == 0 {
		return map[string]any{}
	}
	return map[string]any{
		"type":                 "object",
		"properties":           properties,
		"additionalProperties": false,
	}
}

// combinedValueDelim splits a single combined metadata value into its parts.
// Mirrors Python doc_metadata_service.py _split_combined_values regex
// r"[、,，;；|]+" (Chinese comma 、, ASCII comma ,, full-width comma ，,
// semicolon ;, full-width semicolon ；, pipe |).
var combinedValueDelim = regexp.MustCompile(`[、,，;；|]+`)

// SplitCombinedMetadataValues post-processes a metadata map by splitting
// combined values written to the doc-metadata index, mirroring Python
// api/db/services/doc_metadata_service.py:_split_combined_values (applied at
// both insert_document_metadata:383 and update_document_metadata:468).
//
// Only list-typed values are split (each string element is split on the
// delimiter, trimmed, empties dropped, then flattened and de-duplicated);
// scalar string values are left untouched, matching the Python implementation.
// Non-string / non-list values pass through unchanged.
func SplitCombinedMetadataValues(meta map[string]any) map[string]any {
	if len(meta) == 0 {
		return meta
	}
	out := make(map[string]any, len(meta))
	for k, v := range meta {
		switch val := v.(type) {
		case []string:
			out[k] = splitCombinedStringList(val)
		case []any:
			strs, allStr := toStringSlice(val)
			if !allStr {
				out[k] = v
				continue
			}
			out[k] = splitCombinedStringList(strs)
		default:
			out[k] = v
		}
	}
	return out
}

// splitCombinedStringList splits each element on the combined-value delimiter,
// trims, drops empties, keeps single elements intact, and de-duplicates.
func splitCombinedStringList(items []string) []string {
	out := make([]string, 0, len(items))
	for _, item := range items {
		if item == "" {
			continue
		}
		parts := combinedValueDelim.Split(strings.TrimSpace(item), -1)
		got := false
		for _, p := range parts {
			p = strings.TrimSpace(p)
			if p == "" {
				continue
			}
			out = append(out, p)
			got = true
		}
		if !got {
			out = append(out, item)
		}
	}
	return dedupeMetaStrings(out)
}

// toStringSlice converts a []any to []string when every element is a string,
// reporting allStr=false otherwise.
func toStringSlice(val []any) ([]string, bool) {
	strs := make([]string, 0, len(val))
	for _, e := range val {
		s, ok := e.(string)
		if !ok {
			return nil, false
		}
		strs = append(strs, s)
	}
	return strs, true
}

// dedupeMetaStrings removes duplicates while preserving order.
func dedupeMetaStrings(input []string) []string {
	seen := make(map[string]struct{}, len(input))
	out := make([]string, 0, len(input))
	for _, s := range input {
		if _, ok := seen[s]; !ok {
			seen[s] = struct{}{}
			out = append(out, s)
		}
	}
	return out
}
