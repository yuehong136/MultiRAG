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

package handler

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"regexp"
	"strings"
	"time"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service"
)

type chatLLM interface {
	relatedQuestionsService
	StreamMindMap(context.Context, string, any, []models.Message, func(string) error) error
}

type mindMapRunConfig struct {
	Question string   `json:"question"`
	KBIDs    []string `json:"kb_ids"`
	SearchID string   `json:"search_id,omitempty"`
}

func runMindMap(c *gin.Context, searchSvc *service.SearchService, chunks chunkRetriever, llm chatLLM, mergeSaved bool) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	if user == nil || !validActor(user.ID) {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "User not found")
		return
	}
	var req mindMapRunConfig
	if err := bindObjectJSON(c, &req); err != nil || strings.TrimSpace(req.Question) == "" || len(req.Question) > 100000 || len(req.KBIDs) > 100 || (len(req.KBIDs) == 0 && !mergeSaved) {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, "Invalid mind map request")
		return
	}
	if searchSvc == nil || chunks == nil || llm == nil {
		common.ResponseWithCodeData(c, common.CodeOperatingError, nil, "Mind map unavailable")
		return
	}
	fail := func(err error) {
		switch {
		case errors.Is(err, service.ErrSearchbotAccessDenied), errors.Is(err, service.ErrDatasetAccessDenied):
			common.ResponseWithCodeData(c, common.CodeForbidden, nil, "No authorization for the selected resources")
		case errors.Is(err, service.ErrRetrievalArgument), errors.Is(err, service.ErrSearchbotArgument):
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid mind map request")
		default:
			common.ResponseWithCodeData(c, common.CodeServerError, nil, "Mind map unavailable")
		}
	}
	ctx := c.Request.Context()
	owner, cfg, err := searchSvc.MindMapConfig(ctx, user.ID, req.SearchID)
	if err != nil {
		fail(err)
		return
	}
	var saved []string
	if ids, ok := cfg["kb_ids"]; mergeSaved && ok {
		data, err := json.Marshal(ids)
		if err != nil || ids == nil || json.Unmarshal(data, &saved) != nil {
			fail(service.ErrRetrievalArgument)
			return
		}
	}
	for _, id := range append(saved, req.KBIDs...) {
		if id == "" || strings.TrimSpace(id) != id || len(id) > 128 {
			fail(service.ErrRetrievalArgument)
			return
		}
	}
	ids := mergeMindMapKBIDs(saved, req.KBIDs)
	if len(ids) == 0 || len(ids) > 100 {
		fail(service.ErrRetrievalArgument)
		return
	}
	retrieval := mindMapRetrievalRequest(req.Question, ids, req.SearchID, cfg)
	ranks, err := chunks.RetrievalTest(ctx, retrieval, user.ID)
	if err != nil || ranks == nil {
		fail(err)
		return
	}
	sections := mindMapSections(ranks)
	if len(sections) == 0 {
		common.SuccessWithData(c, mindMapNode{ID: "root", Children: []mindMapNode{}}, "success")
		return
	}
	streamCtx, cancel := context.WithTimeout(ctx, 10*time.Minute)
	defer cancel()
	messages := []models.Message{
		{Role: "system", Content: mindMapPrompt(strings.Join(sections, "\n"))},
		{Role: "user", Content: "Output:"},
	}
	var answer strings.Builder
	err = llm.StreamMindMap(streamCtx, owner, cfg["chat_id"], messages, func(delta string) error {
		if err := streamCtx.Err(); err != nil {
			return err
		}
		answer.WriteString(delta)
		return nil
	})
	if err != nil {
		fail(err)
		return
	}
	if err := streamCtx.Err(); err != nil {
		fail(err)
		return
	}
	common.SuccessWithData(c, parseMindMapMarkdown(answer.String()), "success")
}

func mindMapRetrievalRequest(question string, kbIDs common.StringSlice, searchID string, searchConfig map[string]interface{}) *service.RetrievalTestRequest {
	page := 1
	size := 12
	topK := intFromConfig(searchConfig, "top_k", 1024)
	similarityThreshold := floatFromConfig(searchConfig, "similarity_threshold", 0.2)
	vectorSimilarityWeight := floatFromConfig(searchConfig, "vector_similarity_weight", 0.3)
	req := &service.RetrievalTestRequest{
		DatasetIDs:             kbIDs,
		Question:               question,
		Page:                   &page,
		Size:                   &size,
		TopK:                   &topK,
		SimilarityThreshold:    &similarityThreshold,
		VectorSimilarityWeight: &vectorSimilarityWeight,
		DocIDs:                 stringSliceFromConfig(searchConfig, "doc_ids"),
		Filter:                 mapFromConfig(searchConfig, "meta_data_filter"),
	}
	if searchID != "" {
		req.SearchID = &searchID
	}
	if rerankID, _ := searchConfig["rerank_id"].(string); rerankID != "" {
		req.RerankID = &rerankID
	}
	return req
}

func mindMapSections(ranks *service.RetrievalTestResponse) []string {
	if ranks == nil {
		return nil
	}
	sections := make([]string, 0, len(ranks.Chunks))
	for _, chunk := range ranks.Chunks {
		content, _ := chunk["content_with_weight"].(string)
		if content == "" {
			content, _ = chunk["text"].(string)
		}
		if strings.TrimSpace(content) != "" {
			sections = append(sections, content)
		}
	}
	return sections
}

func mergeMindMapKBIDs(saved []string, requested common.StringSlice) common.StringSlice {
	seen := map[string]bool{}
	merged := make(common.StringSlice, 0, len(saved)+len(requested))
	for _, id := range saved {
		id = strings.TrimSpace(id)
		if id != "" && !seen[id] {
			seen[id] = true
			merged = append(merged, id)
		}
	}
	for _, id := range requested {
		id = strings.TrimSpace(id)
		if id != "" && !seen[id] {
			seen[id] = true
			merged = append(merged, id)
		}
	}
	return merged
}

func intFromConfig(config map[string]interface{}, key string, fallback int) int {
	switch v := config[key].(type) {
	case int:
		return v
	case int64:
		return int(v)
	case float64:
		return int(v)
	case json.Number:
		if n, err := v.Int64(); err == nil {
			return int(n)
		}
	}
	return fallback
}

func floatFromConfig(config map[string]interface{}, key string, fallback float64) float64 {
	switch v := config[key].(type) {
	case float64:
		return v
	case float32:
		return float64(v)
	case int:
		return float64(v)
	case int64:
		return float64(v)
	case json.Number:
		if n, err := v.Float64(); err == nil {
			return n
		}
	}
	return fallback
}

func stringSliceFromConfig(config map[string]interface{}, key string) []string {
	switch v := config[key].(type) {
	case []string:
		return v
	case []interface{}:
		out := make([]string, 0, len(v))
		for _, item := range v {
			if s, ok := item.(string); ok && s != "" {
				out = append(out, s)
			}
		}
		return out
	}
	return nil
}

func mapFromConfig(config map[string]interface{}, key string) map[string]interface{} {
	if m, ok := config[key].(map[string]interface{}); ok {
		return m
	}
	if m, ok := config[key].(entity.JSONMap); ok {
		return map[string]interface{}(m)
	}
	return nil
}

func mindMapPrompt(inputText string) string {
	return `- Role: You're a talent text processor to summarize a piece of text into a mind map.

- Step of task:
  1. Generate a title for user's 'TEXT'.
  2. Classify the 'TEXT' into sections of a mind map.
  3. If the subject matter is really complex, split them into sub-sections and sub-subsections.
  4. Add a short content summary of the bottom level section.

- Output requirement:
  - Generate at least 4 levels.
  - Always try to maximize the number of sub-sections.
  - In language of 'Text'
  - MUST IN FORMAT OF MARKDOWN

-TEXT-
` + inputText + "\n"
}

type mindMapNode struct {
	ID       string        `json:"id"`
	Children []mindMapNode `json:"children"`
}

var mindMapHeadingRe = regexp.MustCompile(`^(#{1,6})\s+(.+)$`)
var mindMapListRe = regexp.MustCompile(`^(\s*)(?:[-*+]|\d+\.)\s+(.+)$`)

func parseMindMapMarkdown(text string) mindMapNode {
	lines := strings.Split(strings.ReplaceAll(service.ExtractVisibleAnswer(text), "\r\n", "\n"), "\n")
	root := mindMapNode{ID: "root", Children: []mindMapNode{}}
	stack := []*mindMapNode{&root}
	listBaseLevel := 1
	lastWasList := false
	for _, line := range lines {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "```") {
			lastWasList = false
			continue
		}
		level := 0
		title := ""
		if m := mindMapHeadingRe.FindStringSubmatch(trimmed); len(m) == 3 {
			level = len(m[1])
			title = cleanMindMapText(m[2])
			lastWasList = false
		} else if m := mindMapListRe.FindStringSubmatch(line); len(m) == 3 {
			rawLevel := len(m[1])/2 + 1
			if !lastWasList {
				listBaseLevel = len(stack)
			}
			level = listBaseLevel + rawLevel - 1
			title = cleanMindMapText(m[2])
			lastWasList = true
		}
		if title == "" {
			lastWasList = false
			continue
		}
		for len(stack) > level {
			stack = stack[:len(stack)-1]
		}
		parent := stack[len(stack)-1]
		parent.Children = append(parent.Children, mindMapNode{ID: title, Children: []mindMapNode{}})
		stack = append(stack, &parent.Children[len(parent.Children)-1])
	}
	if len(root.Children) == 1 {
		return root.Children[0]
	}
	return root
}

func cleanMindMapText(text string) string {
	text = strings.TrimSpace(text)
	text = strings.Trim(text, "`")
	text = strings.Trim(text, "*_ ")
	return strings.TrimSpace(text)
}
