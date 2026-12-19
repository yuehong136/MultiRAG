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
	"context"
	"encoding/json"
	"regexp"
	"strings"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// GenerateRelatedQuestions rejects invalid and inaccessible requests before model resolution.
func (s *SearchbotService) GenerateRelatedQuestions(ctx context.Context, userID, question, searchID string) ([]string, error) {
	if ctx == nil || strings.TrimSpace(userID) == "" || strings.TrimSpace(question) == "" || searchID != strings.TrimSpace(searchID) || len(searchID) > 128 || len(question) > 100000 {
		return nil, ErrSearchbotArgument
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	tenantID := userID
	config := entity.JSONMap{}
	if searchID != "" {
		search, err := s.loadSearch(ctx, userID, searchID)
		if err != nil {
			return nil, err
		}
		if search == nil || strings.TrimSpace(search.TenantID) == "" {
			return nil, ErrSearchbotAccessDenied
		}
		if search.SearchConfig == nil {
			return nil, ErrSearchbotArgument
		}
		tenantID, config = search.TenantID, search.SearchConfig
	}
	if value, exists := config["chat_id"]; exists && value == nil {
		return nil, ErrSearchbotArgument
	}
	selector, err := searchbotSelector(config["chat_id"])
	if err != nil {
		return nil, err
	}
	generation, err := relatedQuestionsConfig(config)
	if err != nil {
		return nil, err
	}
	prompt, err := s.loadPrompt("related_question")
	if err != nil {
		return nil, err
	}
	response, err := s.Chat(ctx, tenantID, selector, []models.Message{
		{Role: "system", Content: prompt},
		{Role: "user", Content: "\nKeywords: " + question + "\nRelated search terms:\n    "},
	}, generation)
	if err != nil {
		return nil, err
	}
	return parseRelatedQuestions(response), nil
}

var relatedQuestionLineRe = regexp.MustCompile(`^\s*[0-9]+\.\s+(.+?)\s*$`)

func relatedQuestionsConfig(config entity.JSONMap) (map[string]interface{}, error) {
	raw, exists := config["llm_setting"]
	if !exists {
		return map[string]interface{}{"temperature": 0.9}, nil
	}
	settings, ok := raw.(map[string]interface{})
	if !ok {
		if typed, valid := raw.(entity.JSONMap); valid {
			settings, ok = map[string]interface{}(typed), true
		}
	}
	if !ok {
		return nil, ErrSearchbotArgument
	}
	data, err := json.Marshal(settings)
	if err != nil {
		return nil, ErrSearchbotArgument
	}
	var parsed struct {
		Temperature *float64  `json:"temperature"`
		TopP        *float64  `json:"top_p"`
		MaxTokens   *int      `json:"max_tokens"`
		Vision      *bool     `json:"vision"`
		Thinking    *bool     `json:"thinking"`
		Stream      *bool     `json:"stream"`
		DoSample    *bool     `json:"do_sample"`
		Stop        *[]string `json:"stop"`
		Effort      *string   `json:"reasoning_effort"`
		EffortAlias *string   `json:"effort"`
		Verbosity   *string   `json:"verbosity"`
	}
	if err := json.Unmarshal(data, &parsed); err != nil || parsed.Temperature != nil && (*parsed.Temperature < 0 || *parsed.Temperature > 2) || parsed.TopP != nil && (*parsed.TopP < 0 || *parsed.TopP > 1) || parsed.MaxTokens != nil && *parsed.MaxTokens < 0 {
		return nil, ErrSearchbotArgument
	}
	result := make(map[string]interface{}, len(settings))
	for key, value := range settings {
		if key != "parameter" {
			result[key] = value
		}
	}
	return result, nil
}

func parseRelatedQuestions(answer string) []string {
	questions := make([]string, 0)
	for _, line := range strings.Split(answer, "\n") {
		if match := relatedQuestionLineRe.FindStringSubmatch(line); len(match) == 2 {
			if question := strings.TrimSpace(match[1]); question != "" {
				questions = append(questions, question)
			}
		}
	}
	return questions
}
