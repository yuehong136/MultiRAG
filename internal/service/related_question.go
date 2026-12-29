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
