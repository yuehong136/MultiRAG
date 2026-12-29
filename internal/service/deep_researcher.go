//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package service

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"time"

	"multirag/internal/utility"
)

const tavilyEndpoint = "https://api.tavily.com/search"

// researchDepth keeps boolean opt-in behavior, but numeric zero disables research
// for this turn. Persisted JSON numbers decode as float64.
func researchDepth(configured, requested any) int {
	if level, ok := requested.(int); ok && level >= 0 && level <= 4 {
		return level
	}
	switch value := configured.(type) {
	case float64:
		if value >= 1 && value <= 4 && value == float64(int(value)) {
			return int(value)
		}
	case int:
		if value >= 1 && value <= 4 {
			return value
		}
	}
	if configured == true || requested == true {
		return 3
	}
	return 0
}

// tavilyRetrieve calls the Tavily Search API.
func tavilyRetrieve(ctx context.Context, endpoint, key, query string) (map[string]interface{}, error) {
	reqBody := map[string]interface{}{
		"query":        query,
		"api_key":      key,
		"search_depth": "advanced",
		"max_results":  6,
	}
	jsonBody, err := json.Marshal(reqBody)
	if err != nil {
		return nil, fmt.Errorf("tavily marshal: %w", err)
	}

	req, err := http.NewRequestWithContext(ctx, "POST", endpoint, bytes.NewReader(jsonBody))
	if err != nil {
		return nil, fmt.Errorf("tavily request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")

	client := &http.Client{Timeout: 15 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("tavily call: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("web search returned HTTP %d", resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if err != nil {
		return nil, fmt.Errorf("tavily read: %w", err)
	}

	var apiResp struct {
		Results []struct {
			URL     string  `json:"url"`
			Title   string  `json:"title"`
			Content string  `json:"content"`
			Score   float64 `json:"score"`
		} `json:"results"`
	}
	if err := json.Unmarshal(body, &apiResp); err != nil {
		return nil, fmt.Errorf("tavily parse: %w", err)
	}

	if len(apiResp.Results) == 0 {
		return nil, nil
	}

	chunks := make([]map[string]interface{}, 0, len(apiResp.Results))
	aggs := make([]interface{}, 0, len(apiResp.Results))
	for _, r := range apiResp.Results {
		id := utility.GenerateToken()
		chunks = append(chunks, map[string]interface{}{
			"chunk_id":            id,
			"content_ltks":        tokenizeText(r.Content),
			"content_with_weight": r.Content,
			"doc_id":              id,
			"docnm_kwd":           r.Title,
			"kb_id":               []interface{}{},
			"important_kwd":       []interface{}{},
			"image_id":            "",
			"similarity":          r.Score,
			"vector_similarity":   1.0,
			"term_similarity":     0,
			"vector":              []interface{}{},
			"positions":           []interface{}{},
			"url":                 r.URL,
		})
		aggs = append(aggs, map[string]interface{}{
			"doc_name": r.Title,
			"doc_id":   id,
			"count":    1,
			"url":      r.URL,
		})
	}

	return map[string]interface{}{
		"chunks":   chunks,
		"doc_aggs": aggs,
	}, nil
}

func chunksFromKBInfos(kbinfos map[string]interface{}) []map[string]interface{} {
	if ch, ok := kbinfos["chunks"].([]map[string]interface{}); ok {
		return ch
	}
	return nil
}
