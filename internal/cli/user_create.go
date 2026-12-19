package cli

import (
	"encoding/json"
	"fmt"
	"net/url"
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
	endpoint := "/" + resource + "s"
	field := "name"
	switch resource {
	case "agent":
		field = "title"
	case "search":
		endpoint = "/searches"
	case "memory":
		endpoint = "/memories"
	}
	body[field] = name
	resp, err := c.HTTPClient.RequestBounded("POST", endpoint, "api", nil, body, 4<<20)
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
	resp, err := c.ListDefaultModels(cmd)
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

// Python datasets store opaque IDs. Go datasets still use the composite selector.
func (c *MultiRAGClient) datasetEmbedding(selector string) (string, error) {
	if opaqueResourceID.MatchString(selector) {
		return selector, nil
	}
	parts := strings.Split(selector, "@")
	if len(parts) != 3 || strings.TrimSpace(parts[0]) == "" {
		return "", fmt.Errorf("expected embedding ID or model@instance@provider")
	}
	cmd := NewCommand("api_list_provider_instance_models")
	cmd.Params["provider_name"], cmd.Params["instance_name"] = parts[2], parts[1]
	response, err := c.CommonListInstanceModelsCommand(cmd)
	if err != nil {
		return "", err
	}
	var value string
	for _, row := range response.(*CommonResponse).Data {
		if row["name"] != parts[0] || row["status"] != "active" {
			continue
		}
		types, _ := row["model_types"].([]any)
		embedding := row["model_type"] == "embedding"
		for _, kind := range types {
			if kind == "embedding" {
				embedding = true
			}
		}
		if !embedding {
			continue
		}
		if value != "" {
			return "", fmt.Errorf("ambiguous embedding model")
		}
		if status, ok := row["effective_status"]; ok {
			id, _ := row["id"].(string)
			if status == "active" && opaqueResourceID.MatchString(id) && row["instance_name"] == parts[1] && row["provider_name"] == parts[2] {
				value = id
			}
		} else {
			value = selector
		}
	}
	if value == "" {
		return "", fmt.Errorf("enabled embedding model not found")
	}
	return value, nil
}

func (c *MultiRAGClient) datasetPipeline(name string) (string, error) {
	if opaqueResourceID.MatchString(name) {
		return name, nil
	}
	var id string
	for offset := 0; offset < 100000; {
		q := url.Values{"canvas_category": {"dataflow_canvas"}, "keywords": {name}, "page": {strconv.Itoa(offset/100 + 1)}, "page_size": {"100"}}
		response, err := c.HTTPClient.RequestBounded("GET", "/agents?"+q.Encode(), "api", nil, nil, 8<<20)
		if err != nil {
			return "", fmt.Errorf("pipeline lookup failed")
		}
		if err := checkResponse("list pipelines", response, true); err != nil {
			return "", err
		}
		var reply struct {
			Data struct {
				Canvas []struct{ ID, Title string }
				Total  *int
			}
		}
		if json.Unmarshal(response.Body, &reply) != nil || reply.Data.Total == nil || len(reply.Data.Canvas) == 0 {
			return "", fmt.Errorf("pipeline not found")
		}
		for _, row := range reply.Data.Canvas {
			if row.Title != name {
				continue
			}
			if id != "" || !opaqueResourceID.MatchString(row.ID) {
				return "", fmt.Errorf("ambiguous or invalid pipeline")
			}
			id = row.ID
		}
		offset += len(reply.Data.Canvas)
		if offset == *reply.Data.Total && id != "" {
			return id, nil
		}
		if offset >= *reply.Data.Total || len(reply.Data.Canvas) != 100 {
			break
		}
	}
	return "", fmt.Errorf("pipeline not found")
}

func (c *MultiRAGClient) APICreateDatasetCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	if _, explicit := cmd.Params["embedding"]; !explicit && len(cmd.Params) == 1 {
		return c.createResource(cmd, "dataset", map[string]any{})
	}
	selector, _ := cmd.Params["embedding"].(string)
	embedding, err := c.datasetEmbedding(selector)
	if err != nil {
		return nil, err
	}
	body := map[string]any{"embedding_model": embedding}
	if parser, ok := cmd.Params["parser_type"].(string); ok && parser != "" {
		body["chunk_method"] = parser
	} else if pipeline, ok := cmd.Params["pipeline"].(string); ok && pipeline != "" {
		id, err := c.datasetPipeline(pipeline)
		if err != nil {
			return nil, err
		}
		body["pipeline_id"], body["parse_type"] = id, 2
	} else {
		return nil, fmt.Errorf("dataset parser or pipeline required")
	}
	return c.createResource(cmd, "dataset", body)
}
