package cli

import (
	"encoding/json"
	"fmt"
	"multirag/internal/engine/types"
	"strings"
)

func (c *MultiRAGClient) DevDeleteMetaCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("USER mode required")
	}
	doc, _ := cmd.Params["doc_id"].(string)
	if strings.TrimSpace(doc) == "" {
		return nil, fmt.Errorf("document required")
	}
	payload := map[string]interface{}{"doc_id": doc}
	if raw, present := cmd.Params["keys"]; present {
		encoded, ok := raw.(string)
		if !ok {
			return nil, fmt.Errorf("keys must be a JSON array string")
		}
		var keys []string
		if err := json.Unmarshal([]byte(encoded), &keys); err != nil {
			return nil, err
		}
		if err := types.ValidateMetadataKeys(keys); err != nil {
			return nil, err
		}
		payload["keys"] = encoded
	}
	response, err := c.HTTPClient.Request("POST", "/document/delete_meta", "api", nil, payload)
	if err != nil {
		return nil, err
	}
	if err := checkAuthResponse("delete metadata", response); err != nil {
		return nil, err
	}
	var result struct {
		Data *bool `json:"data"`
	}
	if err := json.Unmarshal(response.Body, &result); err != nil || result.Data == nil || !*result.Data {
		return nil, fmt.Errorf("metadata deletion was not acknowledged")
	}
	return &SimpleResponse{Message: "Metadata deleted from " + doc}, nil
}
