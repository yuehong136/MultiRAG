package service

import (
	"context"
	"errors"
	"fmt"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"strings"
)

type ChatPipelineService struct {
	modelProviderService *ModelProviderService
	chunks               *ChunkService
}

// AsyncChat runs generation in the caller's request context. A synchronous
// sender provides backpressure and propagates disconnects before session writes.
func (s *ChatPipelineService) AsyncChat(ctx context.Context, userID string, dialog *entity.Chat, messages []map[string]interface{}, config map[string]interface{}, sender func(AnswerFrame) error) (AnswerFrame, error) {
	if len(messages) == 0 || messages[len(messages)-1]["role"] != "user" {
		return AnswerFrame{}, ErrRetrievalArgument
	}
	knowledge, err := s.completionKnowledge(ctx, userID, dialog, messages, config)
	if err != nil {
		return AnswerFrame{}, err
	}
	var answer, reasoning string
	if knowledge.emptyAnswer != nil {
		answer = *knowledge.emptyAnswer
	} else if sender != nil {
		model, err := s.completionModel(ctx, dialog)
		if err != nil {
			return AnswerFrame{}, err
		}
		answer, reasoning, err = streamVisibleAnswer(ctx, model, knowledge.history, s.buildGenConf(dialog, config), knowledge.chunks, knowledge.citations, func(f AnswerFrame) error {
			return sender(withoutNoAnswerCitations(f, knowledge.noAnswer))
		})
		if err != nil {
			return AnswerFrame{}, err
		}
	} else {
		model, err := s.completionModel(ctx, dialog)
		if err != nil {
			return AnswerFrame{}, err
		}
		response, err := model.ChatWithMessages(knowledge.history, s.buildGenConf(dialog, config))
		if err != nil {
			return AnswerFrame{}, err
		}
		if response == nil || response.Answer == nil {
			return AnswerFrame{}, ErrNoVisibleAnswer
		}
		var parser ThinkStreamState
		answer, reasoning = parser.Feed(*response.Answer)
		parser.Finish()
		if response.ReasoningContent != nil {
			reasoning = *response.ReasoningContent + reasoning
		}
		if strings.TrimSpace(answer) == "" {
			return AnswerFrame{}, ErrNoVisibleAnswer
		}
	}
	answer, refs, err := s.finalizeCompletion(ctx, userID, knowledge, answer)
	if err != nil {
		return AnswerFrame{}, err
	}
	return AnswerFrame{Answer: answer, ReasoningContent: reasoning, Reference: refs}, nil
}
func (s *ChatPipelineService) completionModel(ctx context.Context, dialog *entity.Chat) (*models.ChatModel, error) {
	var model *models.ChatModel
	var err error
	if dialog.TenantLLMID != nil {
		model, err = s.modelProviderService.GetChatModelByIDWithContext(ctx, dialog.TenantID, *dialog.TenantLLMID)
	} else {
		model, err = s.modelProviderService.GetChatModelWithContext(ctx, dialog.TenantID, dialog.LLMID)
	}
	if err != nil {
		return nil, err
	}
	if model == nil || model.ModelDriver == nil || model.ModelName == nil {
		return nil, errors.New("chat model unavailable")
	}
	local, api := *model, models.APIConfig{}
	if model.APIConfig != nil {
		api = *model.APIConfig
	}
	api.Context, local.APIConfig = ctx, &api
	return &local, nil
}

func (s *ChatPipelineService) buildSystemPrompt(dialog *entity.Chat) string {
	if dialog.PromptConfig == nil {
		return ""
	}

	system, _ := dialog.PromptConfig["system"].(string)
	return system
}

// processMessages processes messages and handles attachments
func (s *ChatPipelineService) processMessages(messages []map[string]interface{}, dialog *entity.Chat) []map[string]interface{} {
	// Process each message
	processed := make([]map[string]interface{}, len(messages))
	for i, msg := range messages {
		processed[i] = make(map[string]interface{})
		for k, v := range msg {
			processed[i][k] = v
		}

		// Clean content - remove file markers
		if content, ok := msg["content"].(string); ok {
			content = s.cleanContent(content)
			processed[i]["content"] = content
		}
	}

	return processed
}

// cleanContent removes file markers from content
func (s *ChatPipelineService) cleanContent(content string) string {
	// Remove ##N$$ markers
	// This is a simplified version - full implementation would use regex
	return content
}

// modelMessages retains every conversational content value for validation by the model.
// The configured system prompt remains authoritative, as in the legacy session path.
func (s *ChatPipelineService) modelMessages(messages []map[string]interface{}, system string) ([]models.Message, error) {
	history := []models.Message{}
	if system != "" {
		history = append(history, models.Message{Role: "system", Content: system})
	}
	for _, msg := range messages {
		role, ok := msg["role"].(string)
		if !ok || role == "" {
			return nil, errors.New("message role is required")
		}
		if role == "system" {
			continue
		}
		item := models.Message{Role: role, Content: msg["content"]}
		if value, present := msg["reasoning_content"]; present && value != nil {
			text, ok := value.(string)
			if !ok {
				return nil, errors.New("invalid reasoning_content")
			}
			item.ReasoningContent = &text
		}
		history = append(history, item)
	}
	if err := models.ValidateMessages(history); err != nil {
		return nil, err
	}
	return history, nil
}

// buildGenConf builds generation config from dialog and request
func (s *ChatPipelineService) buildGenConf(dialog *entity.Chat, config map[string]interface{}) map[string]interface{} {
	genConf := make(map[string]interface{})

	// Start with dialog's LLM setting
	if dialog.LLMSetting != nil {
		for k, v := range dialog.LLMSetting {
			genConf[k] = v
		}
	}

	// Override with request config
	for k, v := range config {
		genConf[k] = v
	}

	return genConf
}

type completionKnowledge struct {
	history     []models.Message
	chunks      []SourcedChunk
	retrieval   *RetrievalTestResponse
	citations   bool
	emptyAnswer *string
	noAnswer    string
}

func (s *ChatPipelineService) completionKnowledge(ctx context.Context, actor string, dialog *entity.Chat, messages []map[string]interface{}, config map[string]interface{}) (*completionKnowledge, error) {
	template := s.buildSystemPrompt(dialog)
	supplied, _ := config["knowledge"].(string)
	system := strings.ReplaceAll(template, "{knowledge}", supplied)
	history, err := s.modelMessages(s.processMessages(messages, dialog), system)
	if err != nil {
		return nil, err
	}
	knowledge := &completionKnowledge{history: history}
	if len(dialog.KBIDs) == 0 {
		return knowledge, nil
	}
	if s.chunks == nil {
		return nil, errors.New("chat retrieval unavailable")
	}
	kbIDs := []string{}
	for _, value := range dialog.KBIDs {
		id, ok := value.(string)
		if !ok || !exactVectorID(id) {
			return nil, ErrRetrievalArgument
		}
		kbIDs = append(kbIDs, id)
	}
	question := completionQuestion(messages[len(messages)-1]["content"])
	if question == "" {
		return nil, fmt.Errorf("%w: a text question is required for retrieval", ErrRetrievalArgument)
	}
	if dialog.TopN < 0 || dialog.TopN > 100 || dialog.TopK < 0 || dialog.TopK > 2048 {
		return nil, ErrRetrievalArgument
	}
	docIDs, err := completionDocIDs(messages[len(messages)-1])
	if err != nil {
		return nil, err
	}
	page, size, top := 1, max(1, int(dialog.TopN)), int(dialog.TopK)
	if dialog.TopN == 0 {
		docIDs = []string{}
	}
	req := &RetrievalTestRequest{DatasetIDs: kbIDs, Question: question, Page: &page, Size: &size, DocIDs: docIDs, TopK: &top, SimilarityThreshold: &dialog.SimilarityThreshold, VectorSimilarityWeight: &dialog.VectorSimilarityWeight, TenantRerankID: dialog.TenantRerankID, answer: &answerRetrievalOptions{chatTenantID: dialog.TenantID, chatID: dialog.LLMID, rerankTenantID: dialog.TenantID}}
	if dialog.TenantLLMID != nil {
		req.answer.chatID = *dialog.TenantLLMID
	}
	if dialog.TenantRerankID == nil && dialog.RerankID != "" {
		req.RerankID = &dialog.RerankID
	}
	if dialog.MetaDataFilter != nil {
		req.Filter = map[string]interface{}(*dialog.MetaDataFilter)
	}
	citations, err := answerCitationSetting(dialog.PromptConfig, "quote", true)
	if err != nil {
		return nil, err
	}
	citations = citations && dialog.DoRefer != "0"
	if value, exists := dialog.PromptConfig["empty_response"]; exists {
		text, ok := value.(string)
		if !ok {
			return nil, ErrRetrievalArgument
		}
		knowledge.noAnswer = text
	}
	result, err := s.chunks.RetrievalTest(ctx, req, actor)
	if err != nil {
		return nil, err
	}
	if result == nil {
		return nil, errors.New("chat retrieval returned no result")
	}
	chunks, err := NewSourcedChunks(result.Chunks)
	if err != nil {
		return nil, err
	}
	budget, err := answerKnowledgeBudget(DefaultAskTokenBudget, history)
	if err != nil {
		return nil, err
	}
	prompt, selected, err := BuildKnowledgePrompt(chunks, budget)
	if err != nil {
		return nil, err
	}
	knowledge.chunks, knowledge.retrieval, knowledge.citations = selected, result, citations
	if len(selected) == 0 {
		if value, exists := dialog.PromptConfig["empty_response"]; exists {
			text, ok := value.(string)
			if !ok {
				return nil, ErrRetrievalArgument
			}
			if text != "" {
				knowledge.emptyAnswer = &text
				return knowledge, nil
			}
		}
	}
	// Replace only configured placeholders; retain all original turns and image
	// blocks. Without a placeholder, append knowledge to the configured system.
	if prompt != "" {
		if strings.Contains(template, "{knowledge}") {
			system = strings.ReplaceAll(template, "{knowledge}", prompt)
		} else {
			system += "\n\n" + prompt
		}
	}
	if knowledge.citations && len(selected) > 0 {
		system += "\nUse [ID:chunk_id] with actual chunk IDs from the provided knowledge blocks."
	}
	knowledge.history, err = s.modelMessages(s.processMessages(messages, dialog), system)
	return knowledge, err
}

func (s *ChatPipelineService) finalizeCompletion(ctx context.Context, actor string, knowledge *completionKnowledge, answer string) (string, map[string]interface{}, error) {
	if len(knowledge.chunks) == 0 {
		answer, _ = cleanAnswerCitations(answer, nil, false)
		return answer, answerReference(nil), ctx.Err()
	}
	citations := knowledge.citations && !isNoAnswer(answer, knowledge.noAnswer)
	return s.chunks.finalizeCitations(ctx, actor, answer, knowledge.chunks, knowledge.retrieval, citations)
}
