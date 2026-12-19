package cli

import (
	"encoding/json"
	"fmt"
	"net/url"
	"strconv"
	"strings"
)

type resourceCollection struct {
	path      string
	rows      string
	nameField string
}

var resourceCollections = map[string]resourceCollection{
	"agent":   {"/agents", "canvas", "title"},
	"chat":    {"/chats", "chats", "name"},
	"search":  {"/searches", "search_apps", "name"},
	"memory":  {"/memories", "memory_list", "name"},
	"dataset": {"/datasets", "", "name"},
}

func (collection resourceCollection) decodePage(body []byte) ([]map[string]any, int, error) {
	var envelope struct {
		Data          json.RawMessage `json:"data"`
		Total         *int            `json:"total"`
		TotalDatasets *int            `json:"total_datasets"`
	}
	if json.Unmarshal(body, &envelope) != nil {
		return nil, 0, fmt.Errorf("invalid list response")
	}
	rows, total := envelope.Data, envelope.Total
	if collection.rows == "" {
		// Dataset counts are top-level. Reject conflicting compatibility fields.
		if envelope.TotalDatasets != nil {
			if total != nil && *total != *envelope.TotalDatasets {
				return nil, 0, fmt.Errorf("conflicting dataset counts")
			}
			total = envelope.TotalDatasets
		}
	} else {
		var data map[string]json.RawMessage
		if json.Unmarshal(envelope.Data, &data) != nil {
			return nil, 0, fmt.Errorf("invalid list data")
		}
		key := "total"
		if collection.rows == "memory_list" {
			key = "total_count"
		}
		if json.Unmarshal(data[key], &total) != nil {
			return nil, 0, fmt.Errorf("invalid list count")
		}
		rows = data[collection.rows]
	}
	var records []map[string]any
	if json.Unmarshal(rows, &records) != nil || records == nil || total == nil || *total < len(records) {
		return nil, 0, fmt.Errorf("invalid list or count")
	}
	return records, *total, nil
}

// A keyword query can return partial matches. Require a unique exact match across
// every page before issuing a destructive request, including on a short page.
func (c *MultiRAGClient) resolveDropID(collection resourceCollection, name string) (string, error) {
	const pageSize = 100
	seen := make(map[string]bool)
	match, total := "", -1
	for page := 1; page <= 100; page++ {
		query := url.Values{"keywords": {name}, "page": {strconv.Itoa(page)}, "page_size": {strconv.Itoa(pageSize)}}
		resp, err := c.HTTPClient.RequestBounded("GET", collection.path+"?"+query.Encode(), "api", nil, nil, 4<<20)
		if err != nil {
			return "", fmt.Errorf("resource lookup request failed")
		}
		if err := checkResponse("resource lookup", resp, true); err != nil {
			return "", err
		}
		rows, count, err := collection.decodePage(resp.Body)
		if err != nil {
			return "", err
		}
		if total >= 0 && total != count || len(rows) > pageSize || len(seen)+len(rows) > count {
			return "", fmt.Errorf("inconsistent resource list")
		}
		total = count
		for _, row := range rows {
			id, _ := row["id"].(string)
			label, _ := row[collection.nameField].(string)
			if !opaqueResourceID.MatchString(id) || seen[id] || strings.TrimSpace(label) == "" {
				return "", fmt.Errorf("invalid or duplicate resource")
			}
			seen[id] = true
			if label == name {
				if match != "" {
					return "", fmt.Errorf("resource name is ambiguous")
				}
				match = id
			}
		}
		if len(seen) == total {
			if match == "" {
				return "", fmt.Errorf("resource name not found")
			}
			return match, nil
		}
		if len(rows) != pageSize {
			return "", fmt.Errorf("incomplete resource list")
		}
	}
	return "", fmt.Errorf("resource lookup exceeds limit")
}

func (c *MultiRAGClient) APIDropResourceCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	resource := strings.TrimPrefix(cmd.Type, "api_drop_")
	collection, ok := resourceCollections[resource]
	name, _ := cmd.Params[resource+"_name"].(string)
	if !ok || strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("invalid resource or name")
	}
	id, err := c.resolveDropID(collection, name)
	if err != nil {
		return nil, err
	}
	path := collection.path + "/" + id
	var payload map[string]any
	if resource == "dataset" {
		path = collection.path
		payload = map[string]any{"ids": []string{id}}
	}
	resp, err := c.HTTPClient.RequestBounded("DELETE", path, "api", nil, payload, 4<<20)
	if err != nil {
		return nil, fmt.Errorf("delete request failed")
	}
	return HandleSimpleResponse(resp, cmd.Type)
}
