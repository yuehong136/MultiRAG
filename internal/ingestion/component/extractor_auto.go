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

package component

import (
	"context"
	"fmt"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

const (
	autoKeywordPrompt = `## Role
You are a text analyzer.

## Task
Extract the most important keywords/phrases of a given piece of text content.

## Requirements
- Summarize the text content, and give the top %d important keywords/phrases.
- The keywords MUST be in the same language as the given piece of text content.
- The keywords are delimited by ENGLISH COMMA.
- Output keywords ONLY.

---

## Text Content
%s`

	autoQuestionPrompt = `## Role
You are a text analyzer.

## Task
Propose questions about a given piece of text content.

## Requirements
- Understand and summarize the text content, and propose the top %d important questions.
- The questions SHOULD NOT have overlapping meanings.
- The questions SHOULD cover the main content of the text as much as possible.
- The questions MUST be in the same language as the given piece of text content.
- One question per line.
- Output questions ONLY.

---

## Text Content
%s`
)

func (c *ExtractorComponent) enrich(ctx context.Context, db *gorm.DB, in extractorInputs, chunk map[string]any, text string) error {
	if strings.TrimSpace(text) == "" {
		return nil
	}
	for _, task := range []struct {
		key, tokens, prompt, sep string
		count                    int
		split                    func(string) []string
	}{
		{"important_kwd", "important_tks", autoKeywordPrompt, " ", c.Param.AutoKeywords, utility.SplitKeywords},
		{"question_kwd", "question_tks", autoQuestionPrompt, "\n", c.Param.AutoQuestions, utility.SplitQuestions},
	} {
		if _, ok := chunk[task.key]; ok || task.count == 0 {
			continue
		}
		request := in
		request.prompt, request.fieldName = "Output: ", ""
		request.systemPrompt = fmt.Sprintf(task.prompt, task.count, text)
		answer, err := c.call(ctx, db, request, "")
		if err != nil {
			return fmt.Errorf("%s: %w", task.key, err)
		}
		raw, _ := answer.(string)
		if pos := strings.LastIndex(raw, "</think>"); pos >= 0 {
			raw = raw[pos+len("</think>"):]
		}
		if strings.Contains(raw, "**ERROR**") {
			continue
		}
		terms := task.split(raw)
		if len(terms) == 0 {
			continue
		}
		if len(terms) > task.count {
			terms = terms[:task.count]
		}
		tokens, err := tokenizer.New(in.lang).Tokenize(strings.Join(terms, task.sep))
		if err != nil {
			return fmt.Errorf("tokenize %s: %w", task.key, err)
		}
		chunk[task.key], chunk[task.tokens] = terms, tokens
	}
	return nil
}
