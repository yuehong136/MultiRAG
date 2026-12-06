package checkpoint

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

// decodeCheckpointJSON keeps the historical float64 representation wherever it
// round-trips. Integers that would lose decimal digits retain their JSON token.
func decodeCheckpointJSON(data []byte) (interface{}, error) {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var value interface{}
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	if len(bytes.Trim(data[decoder.InputOffset():], " \t\r\n")) != 0 {
		return nil, fmt.Errorf("unexpected data after checkpoint JSON")
	}
	return checkpointNumbers(value)
}

func checkpointNumbers(value interface{}) (interface{}, error) {
	switch v := value.(type) {
	case json.Number:
		number, err := v.Float64()
		if (number >= 1<<53 || number <= -(1<<53)) && !strings.ContainsAny(v.String(), ".eE") {
			// Both the binary value and its shortest JSON spelling must agree.
			exact := strconv.FormatFloat(number, 'f', 0, 64)
			shortest := strconv.FormatFloat(number, 'f', -1, 64)
			if exact != v.String() || shortest != v.String() {
				return v, nil
			}
		}
		return number, err
	case map[string]interface{}:
		for key, field := range v {
			normalized, err := checkpointNumbers(field)
			if err != nil {
				return nil, err
			}
			v[key] = normalized
		}
	case []interface{}:
		for i, entry := range v {
			normalized, err := checkpointNumbers(entry)
			if err != nil {
				return nil, err
			}
			v[i] = normalized
		}
	}
	return value, nil
}

func decodeCheckpointMap(data []byte) (map[string]interface{}, error) {
	value, err := decodeCheckpointJSON(data)
	if err != nil || value == nil {
		return nil, err
	}
	fields, ok := value.(map[string]interface{})
	if !ok {
		return nil, fmt.Errorf("expected checkpoint object, got %T", value)
	}
	return fields, nil
}
