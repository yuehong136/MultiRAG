package component

import (
	"encoding/json"
	"io"
	"strings"
)

// lineInputForm mirrors the single-step debugger's key/name contract.
// The caller's identity is supplied by the handler, never by this form.
func lineInputForm(keys []string) map[string]any {
	form := make(map[string]any, len(keys))
	for _, k := range keys {
		if k != "" && k != "sys.tenant_id" && k != "sys.user_id" {
			form[k] = map[string]any{"name": k, "type": "line"}
		}
	}
	return form
}

// Structured fields are passed as text by the line editor or as decoded
// objects by API clients. Keep large integers intact in either case.
func decodeFormJSON(field string, raw any) (any, error) {
	text, ok := raw.(string)
	if !ok {
		return raw, nil
	}
	decoder := json.NewDecoder(strings.NewReader(text))
	decoder.UseNumber()
	var value any
	if decoder.Decode(&value) != nil || decoder.Decode(new(any)) != io.EOF {
		return nil, &ParamError{Field: field, Reason: "expected a JSON value"}
	}
	return value, nil
}
