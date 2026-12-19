package cli

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

var opaqueResourceID = regexp.MustCompile(`^[0-9a-f]{32}$`)

func (c *MultiRAGClient) createResource(cmd *Command, resource string, body map[string]any) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	name, _ := cmd.Params[resource+"_name"].(string)
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("missing resource name")
	}
	collection := resourceCollections[resource]
	field := collection.nameField
	body[field] = name
	resp, err := c.HTTPClient.RequestBounded("POST", collection.path, "api", nil, body, 4<<20)
	if err != nil {
		return nil, fmt.Errorf("create %s request failed", resource)
	}
	if err := checkResponse(cmd.Type, resp, true); err != nil {
		return nil, err
	}
	var envelope struct {
		Data map[string]any `json:"data"`
	}
	if json.Unmarshal(resp.Body, &envelope) != nil {
		return nil, fmt.Errorf("invalid create response")
	}
	id, _ := envelope.Data["id"].(string)
	if resource == "search" && id == "" {
		id, _ = envelope.Data["search_id"].(string)
	}
	if strings.TrimSpace(id) == "" {
		return nil, fmt.Errorf("missing created resource ID")
	}
	if actual, ok := envelope.Data[field].(string); ok && actual != "" {
		name = actual
	}
	return &CommonDataResponse{Data: map[string]any{"id": id, "name": name}, Duration: resp.Duration}, nil
}

func (c *MultiRAGClient) APICreateChatCommand(cmd *Command) (ResponseIf, error) {
	return c.createResource(cmd, "chat", map[string]any{})
}

func (c *MultiRAGClient) APICreateSearchCommand(cmd *Command) (ResponseIf, error) {
	return c.createResource(cmd, "search", map[string]any{})
}

func (c *MultiRAGClient) APICreateAgentCommand(cmd *Command) (ResponseIf, error) {
	// Initialize an editable agent with the same Begin component as the canvas editor.
	dsl := map[string]any{"components": map[string]any{"begin": map[string]any{
		"obj":      map[string]any{"component_name": "Begin", "params": map[string]any{}},
		"upstream": []string{}, "downstream": []string{},
	}}, "path": []string{}, "history": []string{}, "retrieval": []string{}}
	return c.createResource(cmd, "agent", map[string]any{"dsl": dsl})
}

func (c *MultiRAGClient) APICreateMemoryCommand(cmd *Command) (ResponseIf, error) {
	resp, err := c.APIListDefaultModelsCommand(cmd)
	if err != nil {
		return nil, err
	}
	body := map[string]any{"memory_type": []string{"raw"}}
	for _, row := range resp.(*DefaultModelsResponse).Data.Models {
		if row["enable"] != true {
			continue
		}
		kind, _ := row["model_type"].(string)
		key := map[string]string{"chat": "llm_id", "embedding": "embd_id"}[kind]
		if key == "" {
			continue
		}
		if body[key] != nil {
			return nil, fmt.Errorf("ambiguous default model")
		}
		switch id := row["model_id"].(type) {
		case string:
			if opaqueResourceID.MatchString(id) {
				body[key] = id
			}
		case float64:
			if id > 0 && id <= 1<<53-1 && float64(int64(id)) == id {
				body[key] = strconv.FormatInt(int64(id), 10)
			}
		}
	}
	if body["llm_id"] == nil || body["embd_id"] == nil {
		return nil, fmt.Errorf("enabled chat and embedding defaults required")
	}
	return c.createResource(cmd, "memory", body)
}

func (c *MultiRAGClient) APICreateDatasetCommand(cmd *Command) (ResponseIf, error) {
	return c.createResource(cmd, "dataset", map[string]any{})
}
