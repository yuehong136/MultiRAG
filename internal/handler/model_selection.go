package handler

import (
	"encoding/json"
	"fmt"
	"multirag/internal/entity/models"
	"strings"
)

func validateModelSelection(id *int64, provider, instance, name string) error {
	if id != nil {
		if *id <= 0 || provider != "" || instance != "" || name != "" {
			return fmt.Errorf("select a positive numeric model_id exclusively")
		}
		return nil
	}
	for _, part := range []string{provider, instance, name} {
		if strings.TrimSpace(part) == "" || strings.Contains(part, "@") {
			return fmt.Errorf("provider, instance and model are required")
		}
	}
	return nil
}

// modelSelectionID accepts the registered string ID and the independent numeric binding.
type modelSelectionID struct {
	registered    string
	binding       *int64
	explicitClear bool
}

func (id *modelSelectionID) UnmarshalJSON(data []byte) error {
	if len(data) > 0 && data[0] == '"' {
		if err := json.Unmarshal(data, &id.registered); err != nil {
			return err
		}
		id.explicitClear = id.registered == ""
		if !id.explicitClear && !models.IsRegisteredModelID(id.registered) {
			return fmt.Errorf("expected a 32-character model_id")
		}
		return nil
	}
	return json.Unmarshal(data, &id.binding)
}

func (id modelSelectionID) validate(provider, instance, name string) error {
	if id.explicitClear {
		return fmt.Errorf("model_id must identify a registered model")
	}
	if id.registered != "" {
		if provider != "" || instance != "" || name != "" {
			return fmt.Errorf("select model_id or provider, instance and name exclusively")
		}
		return nil
	}
	return validateModelSelection(id.binding, provider, instance, name)
}
