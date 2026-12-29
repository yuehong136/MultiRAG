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
		Code          *int            `json:"code"`
		RetCode       *int            `json:"retcode"`
		Data          json.RawMessage `json:"data"`
		Total         *int            `json:"total"`
		TotalDatasets *int            `json:"total_datasets"`
	}
	if json.Unmarshal(body, &envelope) != nil {
		return nil, 0, fmt.Errorf("invalid list response")
	}
	rows, total := envelope.Data, envelope.TotalDatasets
	if collection.rows == "" {
		if envelope.Total != nil || envelope.Code == nil || *envelope.Code != 0 || envelope.RetCode != nil {
			return nil, 0, fmt.Errorf("invalid dataset envelope")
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

// listResources verifies each server window before exposing a complete list.
// Searches by name use the same credential and page contract as list commands.
func (c *MultiRAGClient) listResources(kind, keywords string) ([]map[string]any, float64, error) {
	collection, ok := resourceCollections[kind]
	if !ok {
		return nil, 0, fmt.Errorf("unknown resource")
	}
	records := make([]map[string]any, 0)
	seen := make(map[string]bool)
	var duration float64
	expected := -1
	for page := 1; ; page++ {
		if keywords != "" && page > 100 {
			return nil, 0, fmt.Errorf("resource lookup exceeds limit")
		}
		query := url.Values{"page": {strconv.Itoa(page)}, "page_size": {"100"}}
		if keywords != "" {
			query.Set("keywords", keywords)
		}
		resp, err := c.HTTPClient.RequestBounded("GET", collection.path+"?"+query.Encode(), "api", nil, nil, 4<<20)
		if err != nil {
			return nil, 0, fmt.Errorf("list %s request failed", kind)
		}
		if err := checkResponse("list "+kind, resp, true); err != nil {
			return nil, 0, err
		}
		rows, total, err := collection.decodePage(resp.Body)
		if err != nil {
			return nil, 0, err
		}
		if expected >= 0 && expected != total || len(rows) > 100 || len(records)+len(rows) > total {
			return nil, 0, fmt.Errorf("inconsistent %s list", kind)
		}
		expected = total
		duration += resp.Duration
		for _, row := range rows {
			id, _ := row["id"].(string)
			if strings.TrimSpace(id) == "" || seen[id] {
				return nil, 0, fmt.Errorf("invalid or duplicate %s entry", kind)
			}
			seen[id] = true
			records = append(records, row)
		}
		if len(records) == total {
			return records, duration, nil
		}
		if len(rows) == 0 {
			return nil, 0, fmt.Errorf("incomplete %s list", kind)
		}
	}
}
