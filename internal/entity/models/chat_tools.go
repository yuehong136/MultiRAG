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

package models

import (
	"context"
	"encoding/json"
	"fmt"
	"sync"

	"multirag/internal/tokenizer"
)

const (
	defaultMaxRetries = 3
	defaultMaxRounds  = 5
)

// ChatWithTools runs the non-streaming tool-calling loop.
func (cm *ChatModel) ChatWithTools(ctx context.Context, system string, history []Message, chatCfg *ChatConfig) (string, int, error) {
	tc := cm.ToolConfig
	if tc == nil {
		return "", 0, fmt.Errorf("ChatWithTools called without bound tools")
	}

	var toolsList interface{}
	if err := json.Unmarshal([]byte(tc.Tools), &toolsList); err != nil {
		return "", 0, fmt.Errorf("failed to parse tools JSON: %w", err)
	}

	maxRounds := tc.MaxRounds
	if maxRounds <= 0 {
		maxRounds = defaultMaxRounds
	}
	if system != "" && len(history) > 0 && history[0].Role != "system" {
		history = append([]Message{{Role: "system", Content: system}}, history...)
	}

	if chatCfg == nil {
		chatCfg = &cm.ModelConfig
	}
	return runToolLoop(ctx, cm, append([]Message(nil), history...), toolsList, chatCfg, maxRounds)
}

func runToolLoop(ctx context.Context, cm *ChatModel, history []Message, toolsList interface{}, chatCfg *ChatConfig, maxRounds int) (string, int, error) {
	var totalTokens int

	for round := 0; round < maxRounds; round++ {
		select {
		case <-ctx.Done():
			return "", totalTokens, ctx.Err()
		default:
		}
		cfg := *chatCfg
		cfg.Tools = toolsList
		tcChoice := "auto"
		cfg.ToolChoice = &tcChoice

		var resp *ChatResponse
		err := retryToolModel(ctx, cm.ToolConfig.MaxRetries, nil, func() error {
			var callErr error
			resp, callErr = cm.ModelDriver.ChatWithMessages(*cm.ModelName, history, cm.APIConfig, &cfg)
			return callErr
		})
		if err != nil {
			return "", totalTokens, fmt.Errorf("round %d: %w", round, err)
		}
		if resp == nil {
			return "", totalTokens, fmt.Errorf("round %d: nil response", round)
		}

		if len(resp.ToolCalls) == 0 {
			answer := ""
			if resp.Answer != nil {
				answer = *resp.Answer
			}
			if resp.ReasoningContent != nil && *resp.ReasoningContent != "" {
				answer = "<think>" + *resp.ReasoningContent + "</think>" + answer
			}
			totalTokens += tokenizer.NumTokensFromString(answer)
			return answer, totalTokens, nil
		}

		history, err = invokeTools(ctx, history, resp.ToolCalls, toolsList, cm.ToolConfig.ToolCallSession)
		if err != nil {
			return "", totalTokens, err
		}
	}

	// Exceeded max rounds
	history = append(history, Message{
		Role:    "user",
		Content: fmt.Sprintf("Exceed max rounds: %d", maxRounds),
	})
	cfg := *chatCfg
	cfg.Tools = nil
	cfg.ToolChoice = nil
	var resp *ChatResponse
	err := retryToolModel(ctx, cm.ToolConfig.MaxRetries, nil, func() error {
		var callErr error
		resp, callErr = cm.ModelDriver.ChatWithMessages(*cm.ModelName, history, cm.APIConfig, &cfg)
		return callErr
	})
	if err != nil {
		return "", totalTokens, fmt.Errorf("final call: %w", err)
	}
	if resp == nil || resp.Answer == nil {
		return "", totalTokens, fmt.Errorf("final call: no answer")
	}
	totalTokens += tokenizer.NumTokensFromString(*resp.Answer)
	return *resp.Answer, totalTokens, nil
}

// ChatStreamlyWithTools runs the streaming tool-calling loop.
func (cm *ChatModel) ChatStreamlyWithTools(ctx context.Context, system string, history []Message, chatCfg *ChatConfig, sender func(*string, *string) error) (int, error) {
	tc := cm.ToolConfig
	if tc == nil {
		return 0, fmt.Errorf("ChatStreamlyWithTools called without bound tools")
	}

	var toolsList interface{}
	if err := json.Unmarshal([]byte(tc.Tools), &toolsList); err != nil {
		return 0, fmt.Errorf("failed to parse tools JSON: %w", err)
	}

	maxRounds := tc.MaxRounds
	if maxRounds <= 0 {
		maxRounds = defaultMaxRounds
	}
	if system != "" && len(history) > 0 && history[0].Role != "system" {
		history = append([]Message{{Role: "system", Content: system}}, history...)
	}

	if chatCfg == nil {
		chatCfg = &cm.ModelConfig
	}
	return runStreamToolLoop(ctx, cm, append([]Message(nil), history...), toolsList, chatCfg, maxRounds, sender)
}

func runStreamToolLoop(ctx context.Context, cm *ChatModel, history []Message, toolsList interface{}, chatCfg *ChatConfig, maxRounds int, sender func(*string, *string) error) (int, error) {
	var totalTokens int

	for round := 0; round < maxRounds; round++ {
		select {
		case <-ctx.Done():
			return totalTokens, ctx.Err()
		default:
		}
		cfg := *chatCfg
		cfg.Tools = toolsList
		tcChoice := "auto"
		cfg.ToolChoice = &tcChoice
		cfg.Stream = boolPtr(true)
		var tcs []map[string]interface{}
		cfg.ToolCallsResult = &tcs

		reasoningStarted := false
		var answer string
		var pendingThinkClose bool

		outputStarted := false
		err := retryToolModel(ctx, cm.ToolConfig.MaxRetries, &outputStarted, func() error {
			tcs = nil
			return cm.ModelDriver.ChatStreamlyWithSender(*cm.ModelName, history, cm.APIConfig, &cfg, func(delta *string, reason *string) error {
				if reason != nil && *reason != "" || delta != nil && *delta != "" && *delta != "[DONE]" {
					outputStarted = true
				}
				if reason != nil && *reason != "" {
					if !reasoningStarted {
						reasoningStarted = true
						thinkOpen := "<think>"
						if e := sender(&thinkOpen, nil); e != nil {
							return e
						}
					}
					pendingThinkClose = true
					return sender(reason, nil)
				}
				// Reasoning ended, close the think block if open
				if pendingThinkClose {
					pendingThinkClose = false
					thinkClose := "</think>"
					if e := sender(&thinkClose, nil); e != nil {
						return e
					}
				}
				if delta != nil && *delta != "" {
					if *delta == "[DONE]" {
						return nil
					}
					totalTokens += tokenizer.NumTokensFromString(*delta)
					answer += *delta
					if e := sender(delta, nil); e != nil {
						return e
					}
				}
				return nil
			})
		})
		if err != nil {
			return totalTokens, fmt.Errorf("round %d: %w", round, err)
		}
		// Close any unclosed think block after stream completes
		if pendingThinkClose {
			pendingThinkClose = false
			thinkClose := "</think>"
			if e := sender(&thinkClose, nil); e != nil {
				return totalTokens, e
			}
		}
		var toolCalls []map[string]interface{}
		if cfg.ToolCallsResult != nil {
			toolCalls = *cfg.ToolCallsResult
		}

		if answer != "" && len(toolCalls) == 0 {
			return totalTokens, nil
		}
		if len(toolCalls) == 0 {
			return totalTokens, fmt.Errorf("round %d: no content and no tool_calls", round)
		}

		history, err = invokeTools(ctx, history, toolCalls, toolsList, cm.ToolConfig.ToolCallSession)
		if err != nil {
			return totalTokens, err
		}
	}

	// Exceeded max rounds
	history = append(history, Message{
		Role:    "user",
		Content: fmt.Sprintf("Exceed max rounds: %d", maxRounds),
	})
	cfg := *chatCfg
	cfg.Stream = boolPtr(true)
	cfg.Tools = nil
	cfg.ToolChoice = nil
	cfg.ToolCallsResult = nil
	return totalTokens, cm.ModelDriver.ChatStreamlyWithSender(*cm.ModelName, history, cm.APIConfig, &cfg, sender)
}

// invokeTools validates the complete batch before any invocation and keeps
// results in request order even when the session finishes them out of order.
func invokeTools(ctx context.Context, history []Message, calls []map[string]interface{}, tools any, session ToolCallSession) ([]Message, error) {
	if session == nil {
		return nil, fmt.Errorf("tool session is required")
	}
	definitions, _ := tools.([]interface{})
	allowed := map[string]bool{}
	for _, definition := range definitions {
		d, _ := definition.(map[string]interface{})
		f, _ := d["function"].(map[string]interface{})
		n, _ := f["name"].(string)
		if n != "" {
			allowed[n] = true
		}
	}
	type invocation struct {
		id, name string
		args     map[string]interface{}
	}
	batch := make([]invocation, len(calls))
	seen := map[string]bool{}
	for i, call := range calls {
		id, _ := call["id"].(string)
		f, _ := call["function"].(map[string]interface{})
		name, _ := f["name"].(string)
		raw, _ := f["arguments"].(string)
		var args map[string]interface{}
		if id == "" || seen[id] || !allowed[name] || json.Unmarshal([]byte(raw), &args) != nil || args == nil {
			return nil, fmt.Errorf("invalid or unbound tool call at index %d", i)
		}
		seen[id] = true
		batch[i] = invocation{id, name, args}
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	results := make([]Message, len(batch))
	var wg sync.WaitGroup
	for i, call := range batch {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if ctx.Err() != nil {
				return
			}
			value, err := session.ToolCall(call.name, call.args)
			if err != nil {
				value = "Error: " + err.Error()
			}
			results[i] = Message{Role: "tool", ToolCallID: call.id, Content: value}
		}()
	}
	wg.Wait()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	history = append(history, Message{Role: "assistant", ToolCalls: calls})
	return append(history, results...), nil
}

// Repeat only the failing model round. Previously executed tools and emitted
// output are never replayed.
func retryToolModel(ctx context.Context, maxAttempts int, sendStarted *bool, call func() error) error {
	if maxAttempts <= 0 {
		maxAttempts = defaultMaxRetries
	}
	var err error
	for range maxAttempts {
		if err = ctx.Err(); err != nil {
			return err
		}
		err = call()
		if err == nil || sendStarted != nil && *sendStarted {
			return err
		}
	}
	return err
}

func boolPtr(b bool) *bool {
	return &b
}
