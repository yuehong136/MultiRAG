package runtime

import (
	"encoding/json"
	"strings"
)

// FormValue handles typed fields from both canvas inputs and chat resumes.
// A malformed object stays editable as text. Keep large numeric IDs exact.
func FormValue(field map[string]any) any {
	value := field["value"]
	raw, ok := value.(string)
	if !ok || field["type"] != "object" || !json.Valid([]byte(raw)) {
		return value
	}
	decoder := json.NewDecoder(strings.NewReader(raw))
	decoder.UseNumber()
	var parsed any
	if err := decoder.Decode(&parsed); err != nil {
		return raw
	}
	return parsed
}
