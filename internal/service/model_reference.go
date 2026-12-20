package service

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// ModelReference preserves the two wire formats. Registered IDs are opaque
// strings, even when all 32 characters happen to be decimal digits. Positive
// JSON integers still address the separate legacy tenant_llm inventory.
type ModelReference string

func legacyBindingID(ref string) (int64, error) {
	id, err := strconv.ParseInt(ref, 10, 64)
	if err != nil || id <= 0 || strconv.FormatInt(id, 10) != ref {
		return 0, fmt.Errorf("invalid legacy binding ID")
	}
	return id, nil
}

func registeredSelector(selector string) (string, bool) {
	id := strings.TrimPrefix(selector, "model:")
	return id, models.IsRegisteredModelID(id)
}

func validModelReference(ref string) bool {
	if models.IsRegisteredModelID(ref) {
		return true
	}
	_, err := legacyBindingID(ref)
	return err == nil
}

func (ref *ModelReference) UnmarshalJSON(raw []byte) error {
	var id string
	if len(raw) > 0 && raw[0] == '"' {
		if err := json.Unmarshal(raw, &id); err != nil || !models.IsRegisteredModelID(id) {
			return fmt.Errorf("registered model IDs must be 32 lowercase hex characters")
		}
	} else {
		id = string(raw)
		if _, err := legacyBindingID(id); err != nil {
			return err
		}
	}
	*ref = ModelReference(id)
	return nil
}

func (ref ModelReference) MarshalJSON() ([]byte, error) {
	if models.IsRegisteredModelID(string(ref)) {
		return json.Marshal(string(ref))
	}
	if _, err := legacyBindingID(string(ref)); err != nil {
		return nil, err
	}
	return []byte(ref), nil
}

func storedModelTypes(stored *entity.TenantModel) ([]string, error) {
	types := entity.ModelType(stored.ModelType).HumanReadable()
	if len(types) == 0 || int(entity.ModelTypeFromStrings(types)) != stored.ModelType {
		return nil, fmt.Errorf("invalid stored model type")
	}
	return types, nil
}
