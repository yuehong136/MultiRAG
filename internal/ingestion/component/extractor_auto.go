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

	"golang.org/x/sync/errgroup"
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
	tasks := []struct {
		key, tokens, prompt, sep string
		count                    int
		split                    func(string) []string
	}{
		{"important_kwd", "important_tks", autoKeywordPrompt, " ", c.Param.AutoKeywords, utility.SplitKeywords},
		{"question_kwd", "question_tks", autoQuestionPrompt, "\n", c.Param.AutoQuestions, utility.SplitQuestions},
	}
	type result struct {
		terms  []string
		tokens string
	}
	results := make([]result, len(tasks))
	group, work := errgroup.WithContext(ctx)
	for i, task := range tasks {
		if _, ok := chunk[task.key]; ok || task.count == 0 {
			continue
		}
		if err := in.bind(ctx, db); err != nil {
			return err
		}
		request := in
		request.automatic, request.prompt = true, "Output: "
		request.systemPrompt = fmt.Sprintf(task.prompt, task.count, text)
		group.Go(func() error {
			answer, err := c.call(work, db, request, "")
			if err != nil {
				return fmt.Errorf("%s: %w", task.key, err)
			}
			raw, _ := answer.(string)
			if strings.Contains(raw, "**ERROR**") {
				return nil
			}
			terms := task.split(raw)
			if len(terms) == 0 {
				return nil
			}
			terms = terms[:min(len(terms), task.count)]
			tokens, err := tokenizer.New(request.lang).Tokenize(strings.Join(terms, task.sep))
			if err != nil {
				return fmt.Errorf("tokenize %s: %w", task.key, err)
			}
			results[i] = result{terms, tokens}
			return nil
		})
	}
	if err := group.Wait(); err != nil {
		return err
	}
	// Keep the original chunk intact on either failure. Only the caller writes
	// to the shared map after both workers have stopped.
	for i, res := range results {
		if len(res.terms) > 0 {
			chunk[tasks[i].key], chunk[tasks[i].tokens] = res.terms, res.tokens
		}
	}
	return nil
}
