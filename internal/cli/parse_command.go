package cli

import (
	"encoding/json"
	"fmt"
	"multirag/internal/entity/models"
	"net/url"
	"strings"
)

func (c *MultiRAGClient) APIModelParseFileCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("login in USER mode required")
	}
	name, _ := cmd.Params["composite_model_name"].(string)
	if name == "" && c.CurrentModel != nil {
		name = c.CurrentModel.String()
	}
	payload, err := modelSelectionPayload(name)
	if err != nil {
		return nil, err
	}
	file, hasFile := cmd.Params["file"].(string)
	documentURL, hasURL := cmd.Params["url"].(string)
	if hasFile == hasURL {
		return nil, fmt.Errorf("provide FILE or URL exclusively")
	}
	if hasFile && (strings.HasPrefix(strings.ToLower(file), "http://") || strings.HasPrefix(strings.ToLower(file), "https://")) {
		documentURL, hasURL, hasFile = file, true, false
	}
	if hasFile {
		content, err := readMediaFile(file)
		if err != nil {
			return nil, err
		}
		payload["content"] = content
	} else {
		if err := models.ValidateOCRURL(documentURL); err != nil {
			return nil, err
		}
		payload["url"] = documentURL
	}
	response, err := c.HTTPClient.RequestBounded("POST", "/file/parse", "api", nil, payload, models.MaxMediaBytes+65536)
	if err != nil {
		return nil, err
	}
	return parseTaskResponse(response, "submit parse task", false)
}

func (c *MultiRAGClient) APIShowProviderInstanceTaskCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("login in USER mode required")
	}
	provider, _ := cmd.Params["provider_name"].(string)
	instance, _ := cmd.Params["instance_name"].(string)
	if strings.TrimSpace(provider) == "" || strings.TrimSpace(instance) == "" {
		return nil, fmt.Errorf("provider and instance required")
	}
	path := "/providers/" + url.PathEscape(provider) + "/instances/" + url.PathEscape(instance) + "/tasks"
	id, _ := cmd.Params["task_id"].(string)
	if err := models.ValidateTaskID(id); err != nil {
		return nil, err
	}
	path += "/" + id
	response, err := c.HTTPClient.RequestBounded("GET", path, "api", nil, nil, models.MaxMediaBytes+65536)
	if err != nil {
		return nil, err
	}
	result, err := parseTaskResponse(response, "read parse task", false)
	if err != nil {
		return nil, err
	}
	if result.(*CommonResponse).Data[0]["task_id"] != id {
		return nil, fmt.Errorf("task ID mismatch")
	}
	return result, nil
}

func parseTaskResponse(response *Response, action string, list bool) (ResponseIf, error) {
	if err := checkResponse(action, response, true); err != nil {
		return nil, err
	}
	var envelope struct {
		Data json.RawMessage `json:"data"`
	}
	if err := json.Unmarshal(response.Body, &envelope); err != nil {
		return nil, fmt.Errorf("invalid task response")
	}
	if list {
		var tasks []models.ParseTask
		if err := json.Unmarshal(envelope.Data, &tasks); err != nil || tasks == nil {
			return nil, fmt.Errorf("missing task list")
		}
		rows := make([]map[string]any, 0, len(tasks))
		seen := map[string]bool{}
		for _, task := range tasks {
			if seen[task.TaskID] {
				return nil, fmt.Errorf("duplicate task ID")
			}
			seen[task.TaskID] = true
			if err := models.ValidateParseTask(&task, false); err != nil {
				return nil, err
			}
			rows = append(rows, map[string]any{"task_id": task.TaskID, "status": task.Status})
		}
		return &CommonResponse{Data: rows, Duration: response.Duration}, nil
	}
	var task models.ParseTask
	if err := json.Unmarshal(envelope.Data, &task); err != nil {
		return nil, fmt.Errorf("invalid task response")
	}
	if err := models.ValidateParseTask(&task, true); err != nil {
		return nil, err
	}
	rows := make([]map[string]any, 0, len(task.Segments)+1)
	for _, segment := range task.Segments {
		rows = append(rows, map[string]any{"task_id": task.TaskID, "status": task.Status, "index": segment.Index, "content": segment.Content})
	}
	if len(rows) == 0 {
		rows = append(rows, map[string]any{"task_id": task.TaskID, "status": task.Status})
	}
	return &CommonResponse{Data: rows, Duration: response.Duration}, nil
}
