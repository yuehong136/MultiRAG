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
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"golang.org/x/sync/errgroup"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/engine/redis"
	"multirag/internal/entity/models"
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

const autoMetadataPrompt = `## Role: Metadata extraction expert.
## Rules:
 - Strict Evidence Only: Extract a value ONLY if it is explicitly mentioned in the Content.
 - Enum Filter: For any field with an 'enum' list, the list acts as a strict filter. If no element from the list (or its direct synonym) is found in the Content, you MUST NOT extract that field.
 - No Meta-Inference: Do not infer values based on the document's nature, format, or category. If the text does not literally state the information, treat it as missing.
 - Zero-Hallucination: Never invent information or pick a "likely" value from the enum to fill a field.
 - Empty Result: If no matches are found for any field, or if the content is irrelevant, output ONLY {}.
 - Output: ONLY a valid JSON string. No Markdown, no notes.

## Schema for extraction:
%s

## Content to analyze:
%s`

// Resolve the authorized model once before touching the cache or starting
// workers. Custom prompts run afterwards, against the complete enriched list.
func (c *ExtractorComponent) enrichChunks(ctx context.Context, db *gorm.DB, in *extractorInputs) error {
	type job struct {
		index int
		text  string
	}
	var terms []job
	var metadata []job
	copies := map[string][]int{}
	var fields map[string]any
	if c.Param.EnableMetadata > 0 {
		fields = common.Turn2JSONSchema(c.Param.Metadata)
	}
	for i, chunk := range in.chunks {
		if chunk == nil {
			return fmt.Errorf("chunk %d is empty", i)
		}
		text := strings.TrimSpace(getChunkText(chunk))
		if text == "" {
			continue
		}
		_, keywords := chunk["important_kwd"]
		_, questions := chunk["question_kwd"]
		if c.Param.AutoKeywords > 0 && !keywords || c.Param.AutoQuestions > 0 && !questions {
			terms = append(terms, job{i, text})
		}
		if len(fields) > 0 {
			if len(copies[text]) == 0 {
				metadata = append(metadata, job{i, text})
			}
			copies[text] = append(copies[text], i)
		}
	}
	if len(terms)+len(metadata) == 0 {
		return ctx.Err()
	}
	if err := in.bind(ctx, db); err != nil {
		return err
	}
	schema, err := json.Marshal(fields)
	if err != nil {
		return err
	}
	group, work := errgroup.WithContext(ctx)
	group.SetLimit(4)
	for _, job := range terms {
		if work.Err() != nil {
			break
		}
		group.Go(func() error {
			if err := c.enrich(work, db, *in, in.chunks[job.index], job.text); err != nil {
				return fmt.Errorf("chunk %d: %w", job.index, err)
			}
			return nil
		})
	}
	// Buffer separately; keyword and question workers may be updating the
	// same maps. Publish metadata only after joining all siblings.
	results := make([]map[string]any, len(metadata))
	for n, job := range metadata {
		if work.Err() != nil {
			break
		}
		group.Go(func() error {
			parsed, err := c.extractMetadata(work, db, *in, schema, job.text)
			if err != nil {
				return fmt.Errorf("chunk %d metadata: %w", job.index, err)
			}
			results[n] = parsed
			return nil
		})
	}
	if err := group.Wait(); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	for n, parsed := range results {
		if len(parsed) == 0 {
			continue
		}
		for _, index := range copies[metadata[n].text] {
			chunk := in.chunks[index]
			existing, _ := chunk["metadata"].(map[string]any)
			// Prior parser fields win, with stable list union across chunks.
			merged := utility.UpdateMetadataTo(map[string]any{}, parsed)
			chunk["metadata"] = utility.UpdateMetadataTo(merged, existing)
		}
	}
	return nil
}

func metadataCacheKey(tenant, registration string, schema []byte, text string) string {
	encoded, _ := json.Marshal([]string{tenant, registration, string(schema), text})
	return fmt.Sprintf("extractor:metadata:%x", sha256.Sum256(encoded))
}

func (c *ExtractorComponent) parseMetadata(raw string) map[string]any {
	parsed, ok := tryParseJSONObject(raw)
	if !ok {
		return nil
	}
	out := make(map[string]any)
	for _, field := range c.Param.Metadata {
		v, ok := parsed[field.Key]
		if !ok || v == nil {
			continue
		}
		if s, ok := v.(string); ok && strings.TrimSpace(s) == "" {
			continue
		}
		out[field.Key] = v
	}
	return common.SplitCombinedMetadataValues(out)
}

func (c *ExtractorComponent) extractMetadata(ctx context.Context, db *gorm.DB, in extractorInputs, schema []byte, text string) (map[string]any, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	var key string
	cache := redis.Get().GetClient()
	// Defaults without a stable, authorized registration are never shared.
	registration := ""
	if registered, ok := in.chat.(interface{ RegistrationID() string }); ok {
		registration = registered.RegistrationID()
	} else if id := strings.TrimPrefix(strings.TrimSpace(in.llmID), "model:"); in.chat != nil && models.IsRegisteredModelID(id) {
		// Direct IDs resolve through the Eino adapter without the display-name
		// wrapper. bind has already required the exact registration to be active.
		registration = id
	}
	if registration != "" && in.tenantID != "" && cache != nil {
		key = metadataCacheKey(in.tenantID, registration, schema, text)
		if raw, err := cache.Get(ctx, key).Result(); err == nil {
			if parsed := c.parseMetadata(raw); len(parsed) > 0 {
				return parsed, nil
			}
		}
	}
	in.automatic = true
	in.systemPrompt = fmt.Sprintf(autoMetadataPrompt, schema, text)
	in.prompt = "Output: "
	answer, err := c.call(ctx, db, in, "")
	if err != nil {
		return nil, err
	}
	raw, _ := answer.(string)
	parsed := c.parseMetadata(raw)
	if len(parsed) > 0 && key != "" && ctx.Err() == nil {
		data, err := json.Marshal(parsed)
		if err != nil {
			return nil, err
		}
		// Cache availability must not determine whether documents are parsed.
		_ = cache.Set(ctx, key, data, 24*time.Hour).Err()
	}
	return parsed, ctx.Err()
}
