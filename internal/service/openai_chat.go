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
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/tokenizer"
)

type OpenAIChatRequest struct {
	Model     string                   `json:"model"`
	Messages  []map[string]interface{} `json:"messages"`
	Stream    *bool                    `json:"stream,omitempty"`
	ExtraBody interface{}              `json:"extra_body,omitempty"`

	Temperature      *float64 `json:"temperature,omitempty"`
	TopP             *float64 `json:"top_p,omitempty"`
	FrequencyPenalty *float64 `json:"frequency_penalty,omitempty"`
	PresencePenalty  *float64 `json:"presence_penalty,omitempty"`
	MaxTokens        *int     `json:"max_tokens,omitempty"`
}

type OpenAIChatService struct {
	pipeline *ChatPipelineService
	metadata *MetadataService
}

func NewOpenAIChatService(pipeline *ChatPipelineService) *OpenAIChatService {
	return &OpenAIChatService{pipeline: pipeline, metadata: pipeline.metadataService()}
}

func (s *OpenAIChatService) OpenAIChatCompletions(c *gin.Context, userID, chatID string, req *OpenAIChatRequest) {
	ctx := c.Request.Context()
	messages := s.filterMessages(req.Messages)
	if len(messages) == 0 || messages[len(messages)-1]["role"] != "user" {
		s.writeDataError(c, "The last content of this conversation is not from user.")
		return
	}
	if _, err := s.pipeline.modelMessages(messages, ""); err != nil {
		s.writeArgError(c, err.Error())
		return
	}
	dialog, err := readCompletionDialog(ctx, userID, chatID)
	if err != nil {
		s.writeDataError(c, "Chat is unavailable or access was denied.")
		return
	}
	modelName := dialog.LLMID
	if dialog.TenantLLMID != nil {
		modelName = strconv.FormatInt(*dialog.TenantLLMID, 10)
	}
	if req.Model != "" && req.Model != "model" {
		modelName = req.Model
		if !models.IsRegisteredModelID(modelName) {
			modelName, err = searchbotSelector(req.Model)
			if err != nil {
				s.writeArgError(c, "invalid model selector")
				return
			}
		}
		if id, err := strconv.ParseInt(modelName, 10, 64); err == nil {
			dialog.TenantLLMID = &id
		} else {
			dialog.LLMID = modelName
			dialog.TenantLLMID = nil
		}
		if _, err := s.pipeline.completionModel(ctx, dialog); err != nil {
			s.writeArgError(c, "requested model unavailable")
			return
		}
	}
	if modelName == "" {
		modelName = "model"
	}
	config := extractGenerationConfig(req)
	extra, _ := req.ExtraBody.(map[string]interface{})
	reference, _ := extra["reference"].(bool)
	if _, _, err := completionReferenceMetadata(dialog.PromptConfig, extra); err != nil {
		s.writeArgError(c, err.Error())
		return
	}
	if v, ok := extra["reference_metadata"]; ok {
		config["reference_metadata"] = v
	}
	if v, ok := extra["knowledge"]; ok {
		if _, ok := v.(string); !ok {
			s.writeArgError(c, "knowledge must be text")
			return
		}
		config["knowledge"] = v
	}
	if v, ok := extra["metadata_condition"].(map[string]interface{}); ok && len(v) > 0 {
		config["metadata_condition"] = v
	}
	config["quote"] = reference
	id := "chatcmpl-" + uuid.NewString()
	streaming := req.Stream != nil && *req.Stream
	var visible, thinking string
	var sender func(AnswerFrame) error
	if streaming {
		c.Header("Content-Type", "text/event-stream; charset=utf-8")
		c.Header("Cache-Control", "no-cache")
		c.Header("X-Accel-Buffering", "no")
		sender = func(f AnswerFrame) error {
			for _, item := range []struct {
				key      string
				current  string
				previous *string
			}{{"reasoning_content", f.ReasoningContent, &thinking}, {"content", f.Answer, &visible}} {
				if strings.HasPrefix(item.current, *item.previous) {
					delta := strings.TrimPrefix(item.current, *item.previous)
					if delta != "" {
						if err := streamChatCompletionSSE(c, id, modelName, gin.H{"role": "assistant", item.key: delta}, nil, nil); err != nil {
							return err
						}
					}
					*item.previous = item.current
				}
			}
			return ctx.Err()
		}
	}
	frame, err := s.pipeline.AsyncChat(ctx, userID, dialog, messages, config, sender)
	var chunks []map[string]interface{}
	if err == nil && reference {
		chunks, _ = frame.Reference["chunks"].([]map[string]interface{})
		include, fields, _ := completionReferenceMetadata(dialog.PromptConfig, extra)
		if include && len(chunks) > 0 && chunks[0]["id"] == nil {
			chunks, err = s.metadata.EnrichChunksWithDocMetadata(ctx, chunks, userID, fields)
		}
		for _, chunk := range chunks {
			if doc, ok := chunk["doc_id"]; ok {
				chunk["document_id"] = doc
				chunk["document_name"] = chunk["docnm_kwd"]
				chunk["dataset_id"] = chunk["kb_id"]
				delete(chunk, "doc_id")
				delete(chunk, "docnm_kwd")
				delete(chunk, "kb_id")
			}
			if !include {
				delete(chunk, "document_metadata")
			}
		}
		if chunks == nil {
			chunks = []map[string]interface{}{}
		}
	}
	if err != nil {
		if ctx.Err() != nil {
			return
		}
		if !c.Writer.Written() {
			c.Header("Content-Type", "application/json; charset=utf-8")
			s.writeDataError(c, "Chat completion failed.")
		} else {
			if streamChatCompletionSSE(c, id, modelName, gin.H{"content": "**ERROR**: Chat completion failed."}, nil, nil) == nil {
				_, _ = c.Writer.Write([]byte("data: [DONE]\n\n"))
				c.Writer.Flush()
			}
		}
		return
	}
	promptTokens := tokenizer.NumTokensFromString(completionQuestion(messages[len(messages)-1]["content"]))
	contextUsed := 0
	for _, m := range messages {
		contextUsed += tokenizer.NumTokensFromString(completionQuestion(m["content"]))
	}
	completionTokens := tokenizer.NumTokensFromString(frame.Answer)

	usage := gin.H{"prompt_tokens": promptTokens, "completion_tokens": completionTokens, "total_tokens": promptTokens + completionTokens}
	if streaming {
		if err := sender(frame); err != nil {
			return
		}
		delta := gin.H{"role": "assistant", "content": nil}
		if reference {
			delta["reference"] = chunks
			delta["final_content"] = frame.Answer
		}
		if err := streamChatCompletionSSE(c, id, modelName, delta, "stop", usage); err == nil {
			_, _ = c.Writer.Write([]byte("data: [DONE]\n\n"))
			c.Writer.Flush()
		}
		return
	}
	usage["completion_tokens_details"] = gin.H{"reasoning_tokens": contextUsed, "accepted_prediction_tokens": completionTokens, "rejected_prediction_tokens": 0}
	msg := gin.H{"role": "assistant", "content": frame.Answer}
	if reference {
		msg["reference"] = chunks
	}
	if frame.ReasoningContent != "" {
		msg["reasoning_content"] = frame.ReasoningContent
	}
	c.JSON(http.StatusOK, gin.H{"id": id, "object": "chat.completion", "created": time.Now().Unix(), "model": modelName, "choices": []gin.H{{"index": 0, "finish_reason": "stop", "message": msg, "logprobs": nil}}, "usage": usage})
}

func streamChatCompletionSSE(c *gin.Context, id, model string, delta gin.H, finish any, usage gin.H) error {
	if err := c.Request.Context().Err(); err != nil {
		return err
	}
	raw, err := json.Marshal(gin.H{"id": id, "object": "chat.completion.chunk", "created": time.Now().Unix(), "model": model, "choices": []gin.H{{"index": 0, "delta": delta, "finish_reason": finish, "logprobs": nil}}, "usage": usage})
	if err != nil {
		return err
	}
	if _, err = fmt.Fprintf(c.Writer, "data: %s\n\n", raw); err == nil {
		c.Writer.Flush()
	}
	return err
}

func (s *OpenAIChatService) filterMessages(messages []map[string]interface{}) []map[string]interface{} {
	var out []map[string]interface{}
	for _, m := range messages {
		role, _ := m["role"].(string)
		if role == "system" {
			continue
		}
		if role == "assistant" && len(out) == 0 {
			continue
		}
		out = append(out, m)
	}
	return out
}

func extractGenerationConfig(req *OpenAIChatRequest) map[string]interface{} {
	cfg := make(map[string]interface{})
	if req.Temperature != nil {
		cfg["temperature"] = *req.Temperature
	}
	if req.TopP != nil {
		cfg["top_p"] = *req.TopP
	}
	if req.MaxTokens != nil {
		cfg["max_tokens"] = float64(*req.MaxTokens)
	}
	if req.FrequencyPenalty != nil {
		cfg["frequency_penalty"] = *req.FrequencyPenalty
	}
	if req.PresencePenalty != nil {
		cfg["presence_penalty"] = *req.PresencePenalty
	}
	return cfg
}

func (s *OpenAIChatService) writeArgError(c *gin.Context, msg string) {
	c.JSON(http.StatusOK, gin.H{
		"code":    common.CodeArgumentError,
		"data":    nil,
		"message": msg,
	})
}

// writeDataError writes a 102 JSON error envelope (service failure).
func (s *OpenAIChatService) writeDataError(c *gin.Context, msg string) {
	c.JSON(http.StatusOK, gin.H{
		"code":    common.CodeDataError,
		"data":    nil,
		"message": msg,
	})
}

func readCompletionDialog(ctx context.Context, actor, id string) (*entity.Chat, error) {
	if !exactVectorID(actor) || !exactVectorID(id) || dao.DB == nil {
		return nil, ErrChatSessionAccessDenied
	}
	var dialog entity.Chat
	err := dao.DB.WithContext(ctx).Model(&entity.Chat{}).Where("id = ? AND status = ?", id, "1").
		Where("EXISTS (SELECT 1 FROM t_ai_user_tenants AS m JOIN t_ai_users AS u ON u.id = m.user_id JOIN t_ai_tenants AS t ON t.id = m.tenant_id WHERE m.tenant_id = t_ai_dialogs.tenant_id AND m.user_id = ? AND m.status = ? AND u.status = ? AND t.status = ? AND EXISTS (SELECT 1 FROM t_ai_users owner_user WHERE owner_user.id=t.id AND owner_user.status='1') AND m.role IN ('owner','admin','normal'))", actor, "1", "1", "1").First(&dialog).Error
	if err != nil {
		return nil, chatSessionReadError(err)
	}
	if err = loadExactDialogConfig(ctx, &dialog); err != nil {
		return nil, err
	}
	return &dialog, nil
}

func completionReferenceMetadata(prompt, request map[string]interface{}) (bool, []string, error) {
	resolved := map[string]interface{}{}
	for _, config := range []map[string]interface{}{prompt, request} {
		value := config["reference_metadata"]
		if value == nil {
			continue
		}
		m, ok := value.(map[string]interface{})
		if !ok {
			return false, nil, fmt.Errorf("reference_metadata must be an object")
		}
		for k, v := range m {
			resolved[k] = v
		}
	}
	include, _ := resolved["include"].(bool)
	if resolved["fields"] == nil {
		return include, nil, nil
	}
	switch fields := resolved["fields"].(type) {
	case []string:
		return include, fields, nil
	case []interface{}:
		result := []string{}
		for _, value := range fields {
			field, ok := value.(string)
			if !ok {
				return false, nil, fmt.Errorf("reference_metadata.fields must contain strings")
			}
			result = append(result, field)
		}
		return include, result, nil
	default:
		return false, nil, fmt.Errorf("reference_metadata.fields must be an array")
	}
}

// NormalizeOpenAIMessageContent extracts the text parts of an Agent question.
func NormalizeOpenAIMessageContent(content interface{}) (string, error) {
	if content == nil {
		return "", nil
	}
	if s, ok := content.(string); ok {
		return s, nil
	}
	if arr, ok := content.([]interface{}); ok {
		parts := make([]string, 0, len(arr))
		for _, p := range arr {
			pm, ok := p.(map[string]interface{})
			if !ok {
				continue
			}
			if pm["type"] != "text" {
				continue
			}
			t, _ := pm["text"].(string)
			if t != "" {
				parts = append(parts, t)
			}
		}
		return strings.Join(parts, "\n"), nil
	}
	return "", fmt.Errorf("messages[].content must be a string or an array of content parts.")
}
