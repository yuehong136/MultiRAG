package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/google/uuid"
	"go.uber.org/zap"
	"gorm.io/gorm"

	"multirag/internal/agent/audio"
	"multirag/internal/agenticrag"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/tokenizer"
)

type ChatPipelineService struct {
	modelProviderService *ModelProviderService
	chunks               *ChunkService
}

// Keep metadata lookup on the same store and dataset reader as retrieval.
func (s *ChatPipelineService) metadataService() *MetadataService {
	if s == nil || s.chunks == nil {
		return NewMetadataService()
	}
	return &MetadataService{kbDAO: s.chunks.kbDAO, docEngine: s.chunks.docEngine}
}

// AsyncChat runs generation in the caller's request context. A synchronous
// sender provides backpressure and propagates disconnects before session writes.
func (s *ChatPipelineService) AsyncChat(ctx context.Context, userID string, dialog *entity.Chat, messages []map[string]interface{}, config map[string]interface{}, sender func(AnswerFrame) error) (AnswerFrame, error) {
	if dialog == nil || len(messages) == 0 || messages[len(messages)-1]["role"] != "user" {
		return AnswerFrame{}, ErrRetrievalArgument
	}
	if config["audio_output"] == "none" && dialog.PromptConfig != nil {
		turn := *dialog
		turn.PromptConfig = maps.Clone(dialog.PromptConfig)
		turn.PromptConfig["tts"] = false
		dialog = &turn
	}
	timer := common.NewTimer()
	timer.Start()
	tracer := LangfuseClientFromTenant(ctx, dialog.TenantID)
	if tracer != nil {
		id := uuid.NewString()
		started := time.Now().UTC()
		_ = tracer.PostTrace(ctx, LangfuseTrace{ID: id, Name: "chat", UserID: userID, SessionID: dialog.ID, Timestamp: started.Format(time.RFC3339Nano)})
		defer func() {
			_ = tracer.PostGeneration(ctx, LangfuseGeneration{ID: uuid.NewString(), TraceID: id, Name: "chat", Model: dialog.LLMID, StartTime: started.Format(time.RFC3339Nano), EndTime: time.Now().UTC().Format(time.RFC3339Nano), Metadata: map[string]interface{}{"timing": timer.Report()}})
			stop, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			_ = tracer.Shutdown(stop)
		}()
	}
	timer.Enter(common.PhaseRetrieval)
	knowledge, err := s.completionKnowledge(ctx, userID, dialog, messages, config, sender)
	if err != nil {
		return AnswerFrame{}, err
	}
	timer.Exit(common.PhaseRetrieval)
	if knowledge.sql != nil {
		return s.attachSpeech(ctx, dialog, *knowledge.sql)
	}
	timer.Enter(common.PhaseGenerateAnswer)
	defer timer.Exit(common.PhaseGenerateAnswer)
	var answer, reasoning string
	if knowledge.emptyAnswer != nil {
		answer = *knowledge.emptyAnswer
	} else {
		model := knowledge.model
		if model == nil {
			model, err = s.completionModel(ctx, dialog)
			if err != nil {
				return AnswerFrame{}, err
			}
		}
		if ts, ok := config["toolcall_session"].(models.ToolCallSession); ok && config["tools"] != nil {
			model.BindTools(ts, config["tools"])
		}

		settings := s.buildGenConf(dialog, config)
		history, err := fitChatHistory(knowledge.history, model, settings)
		if err != nil {
			return AnswerFrame{}, err
		}
		if sender != nil {
			answer, reasoning, err = streamVisibleAnswer(ctx, model, history, settings, knowledge.chunks, knowledge.citations, func(f AnswerFrame) error {
				f.ReasoningContent = knowledge.researchProgress + f.ReasoningContent
				return sender(withoutNoAnswerCitations(f, knowledge.noAnswer))
			})
			if err != nil {
				return AnswerFrame{}, err
			}
		} else {
			response, err := model.ChatWithMessages(ctx, history, settings, nil)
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
	}
	answer, refs, err := s.finalizeCompletion(ctx, userID, knowledge, answer)
	if err != nil {
		return AnswerFrame{}, err
	}
	frame := AnswerFrame{Answer: answer, ReasoningContent: knowledge.researchProgress + reasoning, Reference: refs}
	if knowledge.emptyAnswer != nil && sender != nil {
		if err := sendEmptyRetrievalAnswer(ctx, frame, sender); err != nil {
			return AnswerFrame{}, err
		}
	}
	return s.attachSpeech(ctx, dialog, frame)
}

// sendEmptyRetrievalAnswer emits a single visible snapshot before the final
// reference-bearing frame. No provider has produced a delta for this answer.
func sendEmptyRetrievalAnswer(ctx context.Context, frame AnswerFrame, sender func(AnswerFrame) error) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	return sender(AnswerFrame{Answer: frame.Answer, ReasoningContent: frame.ReasoningContent, Reference: map[string]interface{}{}})
}

// attachSpeech uses the configured dialog owner's TTS binding. A missing optional
// voice keeps the answer usable; request cancellation still propagates.
func (s *ChatPipelineService) attachSpeech(ctx context.Context, dialog *entity.Chat, frame AnswerFrame) (AnswerFrame, error) {
	enabled, _ := dialog.PromptConfig["tts"].(bool)
	if !enabled || ctx.Err() != nil {
		return frame, ctx.Err()
	}
	text := audio.SpeechText(frame.Answer)
	if text == "" {
		return frame, ctx.Err()
	}
	driver, name, api, err := s.modelProviderService.getModelConfig(ctx, dao.DB, dialog.TenantID, "", entity.ModelTypeTTS)
	if err != nil {
		return frame, ctx.Err()
	}
	speech, ok := driver.(models.TTSDriver)
	if !ok {
		return frame, ctx.Err()
	}
	local := models.APIConfig{}
	if api != nil {
		local = *api
	}
	local.Context = ctx
	out, err := speech.AudioSpeech(ctx, &name, text, &local, &models.TTSConfig{Format: "mp3"}, nil)
	if err != nil {
		common.Warn("Optional speech synthesis failed", zap.Error(err))
	} else if out != nil {
		frame.Audio = out.Audio
	}
	return frame, ctx.Err()
}

// fitChatHistory preserves metadata and non-text parts of retained messages.
// The configured context window and requested output length are distinct.
func fitChatHistory(history []models.Message, model *models.ChatModel, settings map[string]interface{}) ([]models.Message, error) {
	if len(history) == 0 || history[len(history)-1].Role != "user" {
		return nil, fmt.Errorf("%w: final user message required", ErrRetrievalArgument)
	}
	window := tokenizer.DefaultContextWindow
	if limit := model.ModelConfig.MaxTokens; limit != nil && *limit > 0 {
		window = *limit
	}
	costs := make([]tokenizer.MessageCost, len(history))
	for i, message := range history {
		costs[i].System = message.Role == "system"
		if message.ReasoningContent != nil {
			costs[i].Fixed = tokenizer.NumTokensFromString(*message.ReasoningContent)
		}
		if len(message.ToolCalls) > 0 {
			data, err := json.Marshal(message.ToolCalls)
			if err != nil {
				return nil, err
			}
			costs[i].Fixed += tokenizer.NumTokensFromString(string(data))
		}
		if text, ok := message.Content.(string); ok {
			costs[i].Tokens = tokenizer.NumTokensFromString(text)
		} else if message.Content != nil {
			parts, err := models.ContentParts(message.Content)
			if err != nil {
				return nil, err
			}
			for _, part := range parts {
				if part["type"] == "text" {
					costs[i].Tokens += tokenizer.NumTokensFromString(part["text"].(string))
				}
			}
		}
	}
	const overhead = 4
	limits, err := tokenizer.MessageTokenLimits(costs, window, overhead)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrRetrievalArgument, err)
	}
	fitted := make([]models.Message, 0, len(history))
	remaining := window
	for i, message := range history {
		available := limits[i]
		if available < 0 {
			continue
		}
		remaining -= available + costs[i].Fixed + overhead
		if available < costs[i].Tokens {
			if text, ok := message.Content.(string); ok {
				message.Content = tokenizer.TrimContentToTokenLimit(text, available)
			} else {
				parts, err := models.ContentParts(message.Content)
				if err != nil {
					return nil, err
				}
				kept := make([]map[string]any, 0, len(parts))
				for _, part := range parts {
					if part["type"] == "text" {
						text := tokenizer.TrimContentToTokenLimit(part["text"].(string), available)
						if text == "" {
							continue
						}
						available -= tokenizer.NumTokensFromString(text)
						part = maps.Clone(part)
						part["text"] = text
					}
					kept = append(kept, part)
				}
				message.Content = kept
			}
		}
		fitted = append(fitted, message)
	}
	if err := models.ValidateMessages(fitted); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrRetrievalArgument, err)
	}
	if settings != nil {
		if raw, ok := settings["max_tokens"]; ok {
			data, err := json.Marshal(raw)
			var requested int
			if err == nil && json.Unmarshal(data, &requested) == nil && requested > remaining {
				settings["max_tokens"] = remaining
			}
		} else if model.ModelConfig.MaxTokens != nil {
			settings["max_tokens"] = remaining
		}
	}
	return fitted, nil
}

func (s *ChatPipelineService) completionModel(ctx context.Context, dialog *entity.Chat) (*models.ChatModel, error) {
	var model *models.ChatModel
	var err error
	if dialog.TenantLLMID != nil {
		// A comparison can override the model for one turn. Use the chosen
		// registration's capabilities, independently of the saved picker.
		capabilities := entity.ModelTypeChat
		if models.IsRegisteredModelID(*dialog.TenantLLMID) {
			capabilities |= entity.ModelTypeImage2Text
		}
		model, err = s.modelProviderService.chatModelForCapabilities(ctx, dao.DB, dialog.TenantID, *dialog.TenantLLMID, capabilities)
	} else {
		model, err = s.modelProviderService.GetChatModel(ctx, dialog.TenantID, dialog.LLMID)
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
	// Bind the server clock before interpolating request values or retrieval
	// results. Those values are data and may themselves contain "{date}".
	return strings.ReplaceAll(system, "{date}", time.Now().UTC().Format(time.DateTime))
}

// processMessages processes messages and handles attachments
func (s *ChatPipelineService) processMessages(messages []map[string]interface{}) []map[string]interface{} {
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
var legacyCitationMarkers = regexp.MustCompile(`##\d+\$\$`)

func (s *ChatPipelineService) cleanContent(content string) string {
	// Remove ##N$$ markers
	return legacyCitationMarkers.ReplaceAllString(content, "")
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
		switch k {
		case "toolcall_session", "tools", "knowledge", "internet", "metadata_condition", "quote", "reasoning", "audio_output":
			continue
		}
		genConf[k] = v
	}

	return genConf
}

type completionKnowledge struct {
	model            *models.ChatModel
	researchProgress string
	researchStatus   agenticrag.Status
	recheck          func(context.Context) error
	sql              *AnswerFrame
	history          []models.Message
	chunks           []SourcedChunk
	retrieval        *RetrievalTestResponse
	citations        bool
	emptyAnswer      *string
	noAnswer         string
}

func completionRetrievalRequest(dialog *entity.Chat, kbIDs []string, question string, docIDs []string) *RetrievalTestRequest {
	page, size, top := 1, max(1, int(dialog.TopN)), int(dialog.TopK)
	if top < 1 || top > 2048 {
		top = 1024
	}
	if dialog.TopN == 0 {
		docIDs = []string{}
	}
	req := &RetrievalTestRequest{DatasetIDs: kbIDs, Question: question, Page: &page, Size: &size, DocIDs: docIDs, TopK: &top, SimilarityThreshold: &dialog.SimilarityThreshold, VectorSimilarityWeight: &dialog.VectorSimilarityWeight, TenantRerankID: (*ModelReference)(dialog.TenantRerankID), answer: &answerRetrievalOptions{chatTenantID: dialog.TenantID, chatID: dialog.LLMID, rerankTenantID: dialog.TenantID}}
	if dialog.TenantLLMID != nil {
		req.answer.chatID = *dialog.TenantLLMID
	}
	if dialog.TenantRerankID == nil && dialog.RerankID != "" {
		req.RerankID = &dialog.RerankID
	}
	if dialog.MetaDataFilter != nil {
		req.Filter = map[string]interface{}(*dialog.MetaDataFilter)
	}
	return req
}

func (s *ChatPipelineService) completionKnowledge(ctx context.Context, actor string, dialog *entity.Chat, messages []map[string]interface{}, config map[string]interface{}, sender func(AnswerFrame) error) (*completionKnowledge, error) {
	// Attachment data is untrusted runtime content. It must never be
	// interpolated as a prompt template or become the retrieval question.
	originalContent := messages[len(messages)-1]["content"]
	attachmentText := ""
	hasImages := false
	if files := messages[len(messages)-1]["files"]; files != nil {
		texts, images := []string{}, []string{}
		if entries, ok := parseFileDicts(files); ok {
			var err error
			texts, images, err = NewAttachmentService().GetFileContents(ctx, actor, entries, false)
			if err != nil {
				return nil, err
			}
		} else {
			texts, images = splitFileAttachments(files, false)
		}
		if len(images) > 0 {
			hasImages = true
			msg, err := common.ConvertLastUserMsgToMultimodal(messages[len(messages)-1], images, "openai")
			if err != nil {
				return nil, err
			}
			messages = append([]map[string]interface{}(nil), messages...)
			messages[len(messages)-1] = msg
		}
		if text := strings.Join(texts, "\n\n"); strings.TrimSpace(text) != "" {
			attachmentText = "\n" + text
		}
	}
	template := s.buildSystemPrompt(dialog)
	retrieveKnowledge := len(dialog.KBIDs) > 0 || s.shouldUseWebSearch(dialog, config["internet"])
	if parameters, present := dialog.PromptConfig["parameters"]; present {
		retrieveKnowledge = len(dialog.KBIDs) > 0 && strings.Contains(template, "{knowledge}")
		entries, ok := parameters.([]interface{})
		if !ok && parameters != nil {
			return nil, ErrRetrievalArgument
		}
		for _, entry := range entries {
			param, ok := entry.(map[string]interface{})
			if !ok {
				return nil, ErrRetrievalArgument
			}
			key, _ := param["key"].(string)
			if key == "" {
				return nil, ErrRetrievalArgument
			}
			if key == "date" {
				continue
			}
			if key == "knowledge" {
				retrieveKnowledge = true
				continue
			}
			value, exists := config[key]
			if !exists {
				optional, _ := param["optional"].(bool)
				if !optional {
					return nil, fmt.Errorf("%w: missing prompt parameter %s", ErrRetrievalArgument, key)
				}
				value = " "
			}
			template = strings.ReplaceAll(template, "{"+key+"}", fmt.Sprint(value))
		}
	}
	supplied, _ := config["knowledge"].(string)
	system := strings.ReplaceAll(template, "{knowledge}", supplied)
	history, err := s.modelMessages(s.processMessages(messages), system+attachmentText)
	if err != nil {
		return nil, err
	}
	knowledge := &completionKnowledge{history: history}
	if len(dialog.KBIDs) == 0 && !s.shouldUseWebSearch(dialog, config["internet"]) {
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
	question := completionQuestion(originalContent)
	if question == "" {
		return nil, fmt.Errorf("%w: a text question is required for retrieval", ErrRetrievalArgument)
	}
	if dialog.TopN < 0 || dialog.TopN > 100 {
		return nil, ErrRetrievalArgument
	}
	docIDs, err := completionDocIDs(messages[len(messages)-1])
	if err != nil {
		return nil, err
	}
	req := completionRetrievalRequest(dialog, kbIDs, question, docIDs)
	citations, err := answerCitationSetting(dialog.PromptConfig, "quote", true)
	if err != nil {
		return nil, err
	}
	citations = citations && dialog.DoRefer != "0"
	if quote, ok := config["quote"].(bool); ok {
		citations = citations && quote
	}
	kbs := make([]*entity.Knowledgebase, 0, len(kbIDs))
	fieldMap := make(map[string]interface{})
	for _, id := range kbIDs {
		kb, err := s.chunks.kbDAO.GetReadableByID(ctx, dao.DB, id, actor)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrDatasetAccessDenied
		}
		if err != nil {
			return nil, err
		}
		if _, err := searchbotTenant(ctx, kb.TenantID); err != nil {
			return nil, ErrDatasetAccessDenied
		}
		kbs = append(kbs, kb)
		fields, _ := kb.ParserConfig["field_map"].(map[string]interface{})
		for key, value := range fields {
			fieldMap[key] = value
		}
	}
	if !retrieveKnowledge {
		return knowledge, nil
	}
	if condition, ok := config["metadata_condition"].(map[string]interface{}); ok && len(condition) > 0 {
		metadata, err := s.metadataService().GetFlattedMetaByKBsContext(ctx, kbIDs)
		if err != nil {
			return nil, err
		}
		matched := MetadataConditionToDocIDs(metadata, condition)
		if matched != "" {
			selected := strings.Split(matched, ",")
			if docIDs != nil {
				allowed := map[string]bool{}
				for _, id := range docIDs {
					allowed[id] = true
				}
				filtered := []string{}
				for _, id := range selected {
					if allowed[id] {
						filtered = append(filtered, id)
					}
				}
				selected = filtered
			}
			if matched == "-999" {
				selected = []string{}
			}
			req.DocIDs = selected
		}
	}
	if req.DocIDs == nil && len(req.Filter) == 0 && len(fieldMap) > 0 && len(kbTenantIDStrings(kbs)) == 1 && (s.chunks.engineType == "elasticsearch" || s.chunks.engineType == "infinity" && len(kbs) == 1) {
		model, err := s.completionModel(ctx, dialog)
		if err != nil {
			return nil, err
		}
		row, err := s.useSQL(ctx, dialog, kbs, question, model, fieldMap, citations)
		if err != nil {
			return nil, err
		}
		if row != nil {
			answer, _ := row["answer"].(string)
			refs, _ := row["reference"].(map[string]interface{})
			if !citations {
				answer = legacyCitationMarkers.ReplaceAllString(answer, "")
				refs = answerReference(nil)
			}
			knowledge.sql = &AnswerFrame{Answer: answer, Reference: refs}
			return knowledge, nil
		}
	}
	if value, exists := dialog.PromptConfig["empty_response"]; exists {
		text, ok := value.(string)
		if !ok {
			return nil, ErrRetrievalArgument
		}
		knowledge.noAnswer = text
	}
	if keyword, ok := dialog.PromptConfig["keyword"].(bool); ok {
		req.Keyword = &keyword
	}
	if use, ok := dialog.PromptConfig["use_kg"].(bool); ok {
		req.UseKG = &use
	}
	if languages, ok := dialog.PromptConfig["cross_languages"].([]interface{}); ok {
		for _, v := range languages {
			language, ok := v.(string)
			if !ok {
				return nil, ErrRetrievalArgument
			}
			req.CrossLanguages = append(req.CrossLanguages, language)
		}
	}
	if refine, _ := dialog.PromptConfig["refine_multiturn"].(bool); refine && len(messages) > 1 {
		model, err := s.completionModel(ctx, dialog)
		if err != nil {
			return nil, err
		}
		language := ""
		if dialog.Language != nil {
			language = *dialog.Language
		}
		req.Question, err = FullQuestion(ctx, model, messages, language)
		if err != nil && ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
	web := s.shouldUseWebSearch(dialog, config["internet"])
	var result *RetrievalTestResponse
	if depth := researchDepth(dialog.PromptConfig["reasoning"], config["reasoning"]); depth > 0 {
		knowledge.model, err = s.completionModel(ctx, dialog)
		if err != nil {
			return nil, err
		}
		request := agenticrag.Request{
			Question: question, Query: req.Question, Depth: depth, History: researchHistory(history),
			Complete: planningComplete(knowledge.model),
			Progress: func(message string) error {
				if sender == nil {
					return ctx.Err()
				}
				knowledge.researchProgress += message + "\n"
				return sender(AnswerFrame{ReasoningContent: knowledge.researchProgress})
			},
		}
		if web {
			key, _ := dialog.PromptConfig["tavily_api_key"].(string)
			request.Web = researchWeb(tavilyEndpoint, key)
		}
		result, knowledge.researchStatus, knowledge.recheck, err = s.agenticSearch(ctx, actor, req, request)
		if err != nil {
			return nil, err
		}
	} else {
		result = &RetrievalTestResponse{}
		if len(kbIDs) > 0 {
			result, err = s.chunks.RetrievalTest(ctx, req, actor)
			if err != nil {
				return nil, err
			}
		}
		if result == nil {
			return nil, fmt.Errorf("chat retrieval returned no result")
		}
		if use, _ := dialog.PromptConfig["toc_enhance"].(bool); use && len(result.Chunks) > 0 && req.DocIDs == nil && len(req.Filter) == 0 {
			mdl, err := s.completionModel(ctx, dialog)
			if err != nil {
				return nil, err
			}
			info := map[string]interface{}{"chunks": result.Chunks}
			_, err = NewTOCEnhancer(s.chunks.docEngine, mdl, kbTenantIDStrings(kbs), kbIDs, req.Question, *req.Size).Enhance(ctx, info)
			if err != nil {
				return nil, err
			}
			result.Chunks = chunksFromKBInfos(info)
		}
		if web {
			key, _ := dialog.PromptConfig["tavily_api_key"].(string)
			info, err := tavilyRetrieve(ctx, tavilyEndpoint, key, question)
			if err != nil {
				return nil, err
			}
			result.Chunks = append(result.Chunks, chunksFromKBInfos(info)...)
		}
	}
	include, fields, err := completionReferenceMetadata(dialog.PromptConfig, config)
	if err != nil {
		return nil, err
	}
	if include {
		result.Chunks, err = s.metadataService().EnrichChunksWithDocMetadata(ctx, result.Chunks, actor, fields)
		if err != nil {
			return nil, err
		}
	}
	chunks, err := NewSourcedChunks(result.Chunks)
	if err != nil {
		return nil, err
	}
	window := tokenizer.DefaultContextWindow
	if len(chunks) > 0 {
		if knowledge.model == nil {
			knowledge.model, err = s.completionModel(ctx, dialog)
			if err != nil {
				return nil, err
			}
		}
		if limit := knowledge.model.ModelConfig.MaxTokens; limit != nil && *limit > 0 {
			window = *limit
		}
	}
	budget, err := answerKnowledgeBudget(window, history)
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
			if text != "" && attachmentText == "" && !hasImages {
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
	switch knowledge.researchStatus {
	case agenticrag.Partial:
		system += "\nAnswer only the supported parts. Clearly identify the parts for which evidence is missing."
	case agenticrag.Conflict:
		system += "\nDistinguish conflicting sources and explain what cannot be resolved. Do not silently choose a side."
	case agenticrag.Insufficient:
		if attachmentText == "" && !hasImages {
			system += "\nThe search did not establish an answer. Explain that there is insufficient evidence in the user's language. Do not invent claims or citations."
		}
	}
	if knowledge.citations && len(selected) > 0 {
		system += "\nUse [ID:chunk_id] with actual chunk IDs from the provided knowledge blocks."
	}
	knowledge.history, err = s.modelMessages(s.processMessages(messages), system+attachmentText)
	return knowledge, err
}

func (s *ChatPipelineService) finalizeCompletion(ctx context.Context, actor string, knowledge *completionKnowledge, answer string) (string, map[string]interface{}, error) {
	if knowledge.recheck != nil {
		if err := knowledge.recheck(ctx); err != nil {
			return "", nil, err
		}
	}
	if len(knowledge.chunks) == 0 {
		answer, _ = cleanAnswerCitations(answer, nil, false)
		return answer, answerReference(nil), ctx.Err()
	}
	citations := knowledge.citations && !isNoAnswer(answer, knowledge.noAnswer)
	if citations && knowledge.retrieval.embedding == nil {
		// Web-only results have no dataset embedding binding. Retain explicit source IDs.
		clean, referenced := cleanAnswerCitations(answer, knowledge.chunks, true)
		return clean, answerReference(referenced), ctx.Err()
	}
	return finalizeCitations(ctx, s.chunks, actor, answer, knowledge.chunks, knowledge.retrieval, citations)
}

// SQL retrieval system + user prompts, dispatched by engine type.
// Mirrors dialog_service.py:1031-1105. The Go port previously used a
// single engine-agnostic prompt, which made Infinity/OceanBase queries
// fail because the LLM didn't know to use json_extract_string. These
// constants restore parity with Python's three-way engine dispatch.

// infinitySQLSysPrompt is for Infinity's JSON 'chunk_data' column.
// References docnm (no _kwd suffix) per the Python prompt at
// dialog_service.py:1035-1052.
const infinitySQLSysPrompt = `You are a Database Administrator. Write SQL for a table with JSON 'chunk_data' column.

JSON Extraction: json_extract_string(chunk_data, '$.FieldName')
Numeric Cast: CAST(json_extract_string(chunk_data, '$.FieldName') AS INTEGER/FLOAT)
NULL Check: json_extract_isnull(chunk_data, '$.FieldName') == false

RULES:
1. Use EXACT field names (case-sensitive) from the list below
2. For SELECT: include doc_id, docnm, and json_extract_string() for requested fields
3. For COUNT: use COUNT(*) or COUNT(DISTINCT json_extract_string(...))
4. Add AS alias for extracted field names
5. DO NOT select 'content' field
6. Only add NULL check (json_extract_isnull() == false) in WHERE clause when:
   - Question asks to "show me" or "display" specific columns
   - Question mentions "not null" or "excluding null"
   - Add NULL check for count specific column
   - DO NOT add NULL check for COUNT(*) queries (COUNT(*) counts all rows including nulls)
7. json_extract_string() returns JSON-quoted strings ("value"), so WHERE comparisons MUST wrap values in double-quotes inside single-quotes (no spaces between quotes): '"value"' (e.g. WHERE json_extract_string(chunk_data, '$.name') = '"Alice"')
8. For partial text search, use LIKE with wildcards: '"%value%"' (e.g. WHERE json_extract_string(chunk_data, '$.name') LIKE '"%Alice%"')
9. Output ONLY the SQL, no explanations`

// infinitySQLUserPromptTemplate has 4 %s placeholders:
// table_name, comma-joined field names, bullet list of field names,
// question. Mirrors dialog_service.py:1053-1059.
const infinitySQLUserPromptTemplate = `Table: %s
Fields (EXACT case): %s
%s
Question: %s
Write SQL using json_extract_string() with exact field names. Include doc_id, docnm for data queries. Only SQL.`

// oceanbaseSQLSysPrompt is identical to Infinity's but uses docnm_kwd
// (the _kwd suffix is the OceanBase convention). Mirrors
// dialog_service.py:1064-1081.
const oceanbaseSQLSysPrompt = `You are a Database Administrator. Write SQL for a table with JSON 'chunk_data' column.

JSON Extraction: json_extract_string(chunk_data, '$.FieldName')
Numeric Cast: CAST(json_extract_string(chunk_data, '$.FieldName') AS INTEGER/FLOAT)
NULL Check: json_extract_isnull(chunk_data, '$.FieldName') == false

RULES:
1. Use EXACT field names (case-sensitive) from the list below
2. For SELECT: include doc_id, docnm_kwd, and json_extract_string() for requested fields
3. For COUNT: use COUNT(*) or COUNT(DISTINCT json_extract_string(...))
4. Add AS alias for extracted field names
5. DO NOT select 'content' field
6. Only add NULL check (json_extract_isnull() == false) in WHERE clause when:
   - Question asks to "show me" or "display" specific columns
   - Question mentions "not null" or "excluding null"
   - Add NULL check for count specific column
   - DO NOT add NULL check for COUNT(*) queries (COUNT(*) counts all rows including nulls)
7. Output ONLY the SQL, no explanations`

// oceanbaseSQLUserPromptTemplate — same shape as Infinity, docnm_kwd in
// the trailing sentence. Mirrors dialog_service.py:1082-1088.
const oceanbaseSQLUserPromptTemplate = `Table: %s
Fields (EXACT case): %s
%s
Question: %s
Write SQL using json_extract_string() with exact field names. Include doc_id, docnm_kwd for data queries. Only SQL.`

// esSQLSysPrompt is for Elasticsearch / OpenSearch / default engines
// where fields are direct columns (no JSON extraction). Mirrors
// dialog_service.py:1092-1100.
const esSQLSysPrompt = `You are a Database Administrator. Write SQL queries.

RULES:
1. Use EXACT field names from the schema below (e.g., product_tks, not product)
2. Quote field names starting with digit: "123_field"
3. Add IS NOT NULL in WHERE clause when:
   - Question asks to "show me" or "display" specific columns
4. Include doc_id/docnm in non-aggregate statement
5. Output ONLY the SQL, no explanations`

// esSQLUserPromptTemplate — 3 %s placeholders: table_name, bullet
// list with types, question. Mirrors dialog_service.py:1101-1105.
const esSQLUserPromptTemplate = `Table: %s
Available fields:
%s
Question: %s
Write SQL using exact field names above. Include doc_id, docnm_kwd for data queries. Only SQL.`

// SQL retrieval repair prompts, split into TWO flows × TWO engine
// families, mirroring dialog_service.py:repair_table_for_missing_source_columns
// (lines 1129-1156) and the execution-error retry at lines 1164-1205.
//
// The previous single-template repair was generic and could not tell
// the LLM to keep using json_extract_string on Infinity, which led
// to fragile repairs. Per-engine prompts make the syntax intent
// explicit on the repair path too.
//
// Flow A (missing-source-columns): the SQL executed successfully but
// the result set is missing doc_id / docnm* columns. We call the LLM
// to rewrite the SQL with those columns added.
// Flow B (execution-error): the SQL failed to execute at all
// (syntax error, unknown column, etc.). We call the LLM with the
// error message and ask for a corrected SQL.
//
// Engine family A (Infinity / OceanBase): data lives in a JSON
// 'chunk_data' column, so JSON-extraction syntax must be preserved.
// Engine family B (Elasticsearch / OpenSearch / default): fields
// are direct columns.

// infinityMissingColumnsRepairPromptTemplate — 5 %s args:
// table_name, JSON field bullets, question, previous_sql,
// expected_doc_name_column. Mirrors dialog_service.py:1132-1143.
// OceanBase shares this template (line 1130 dispatch) with
// expected_doc_name_column="docnm_kwd" instead of "docnm".
const infinityMissingColumnsRepairPromptTemplate = `Table name: %s;
JSON fields available in 'chunk_data' column (use exact names):
%s

Question: %s
Previous SQL:
%s

The previous SQL result is missing required source columns for citations.
Rewrite SQL to keep the same query intent and include doc_id and %s in the SELECT list.
For extracted JSON fields, use json_extract_string(chunk_data, '$.field_name').
Return ONLY SQL.`

// esMissingColumnsRepairPromptTemplate — 4 %s args: table_name,
// ES field bullets (with types), question, previous_sql. Mirrors
// dialog_service.py:1145-1155.
const esMissingColumnsRepairPromptTemplate = `Table name: %s
Available fields:
%s

Question: %s
Previous SQL:
%s

The previous SQL result is missing required source columns for citations.
Rewrite SQL to keep the same query intent and include doc_id and docnm_kwd in the SELECT list.
Return ONLY SQL.`

// infinityExecutionErrorRepairPromptTemplate — 4 %s args:
// table_name, JSON field bullets, question, error. Mirrors
// dialog_service.py:1168-1181. Used for both Infinity and OceanBase
// (line 1165 dispatch).
const infinityExecutionErrorRepairPromptTemplate = `
Table name: %s;
JSON fields available in 'chunk_data' column (use these exact names in json_extract_string):
%s

Question: %s
Please write the SQL using json_extract_string(chunk_data, '$.field_name') with the field names from the list above. Only SQL, no explanations.


The SQL error you provided last time is as follows:
%s

Please correct the error and write SQL again using json_extract_string(chunk_data, '$.field_name') syntax with the correct field names. Only SQL, no explanations.`

// esExecutionErrorRepairPromptTemplate — 4 %s args: table_name,
// ES field bullets (with types), question, error. Mirrors
// dialog_service.py:1184-1198.
const esExecutionErrorRepairPromptTemplate = `
Table name: %s;
Table of database fields are as follows (use the field names directly in SQL):
%s

Question are as follows:
%s
Please write the SQL using the exact field names above, only SQL, without any other explanations or text.


The SQL error you provided last time is as follows:
%s

Please correct the error and write SQL again using the exact field names above, only SQL, without any other explanations or text.`

// useSQL is the Go port of dialog_service.use_sql
// (api/db/services/dialog_service.py:914-1226). It branches on the
// active document engine, asks the chat model to produce SQL,
// optionally repairs it once, and executes the query.
//
// The caller is responsible for resolving fieldMap (typically via
// s.KbService.GetFieldMap in AsyncChat before invoking this) so the
// structured-schema lookup happens once per request and is observable
// in logs at the AsyncChat call site. Pass nil/empty to short-circuit.
//
// Returns:
//
//   - ans: a map mirroring the Python use_sql return shape:
//
//     {"answer": <string>, "reference": {"chunks": [], "doc_aggs": [], "total": <int>}}
//
//     or nil when SQL retrieval doesn't apply / produced no usable
//     result. The caller checks `ans != nil && (ans["answer"] != ""
//     or non-empty chunks)` to decide whether to short-circuit.
//
//   - err: non-nil when something went wrong; caller should log and fall
//     through.
func (s *ChatPipelineService) useSQL(
	ctx context.Context,
	chat *entity.Chat,
	kbs []*entity.Knowledgebase,
	question string,
	chatModel *models.ChatModel,
	fieldMap map[string]interface{},
	quote bool,
) (ans map[string]interface{}, err error) {
	if chat == nil || chatModel == nil || len(kbs) == 0 {
		return nil, nil
	}

	if len(fieldMap) == 0 {
		// No structured schema → SQL retrieval doesn't apply.
		return nil, nil
	}

	docEngine := s.chunks.docEngine
	if docEngine == nil {
		return nil, nil
	}

	// Build the table name. Infinity: multirag_{tenant}_{kb_id} (one per
	// KB). ES: multirag_{tenant} (kb_id in WHERE).
	tableName := chatTableName(kbs[0].TenantID, kbs, string(s.chunks.engineType))
	if tableName == "" {
		return nil, ErrRetrievalArgument
	}

	// Build engine-specific prompts. Mirrors the three-way dispatch
	// at dialog_service.py:1031-1105.
	engineName := string(s.chunks.engineType)
	sysPrompt, userPrompt, overrideSQL := buildSQLPrompts(engineName, tableName, question, fieldMap)

	// Step 1: generate SQL. If the question is a "how many rows in the
	// dataset" row-count question, buildSQLPrompts returns a hard-coded
	// override and we skip the LLM call entirely (matches Python
	// row_count_override at dialog_service.py:1034/1063).
	var sqlText string
	if overrideSQL != "" {
		sqlText = normalizeSQL(overrideSQL)
		common.Debug("SQL retrieval: using row-count override")
	} else {
		var sqlErr error
		sqlText, sqlErr = generateSQL(ctx, chatModel, sysPrompt, userPrompt)
		if sqlErr != nil {
			common.Warn("SQL retrieval: LLM generation failed", zap.Error(sqlErr))
			return nil, sqlErr
		}
	}

	// Step 1.5: inject the kb_id WHERE filter for ES / OS / OceanBase.
	// No-op for Infinity (the table name already encodes the KB scope).
	// Mirrors add_kb_filter at dialog_service.py:992-1021, called from
	// get_table right after normalize_sql.
	if filtered, ok := addKBFilter(sqlText, engineName, kbs); ok {
		sqlText = filtered
	} else {
		return nil, ErrRetrievalArgument
	}

	// Step 2: try to execute. On failure, repair once with the
	// engine-specific execution-error prompt so the LLM regenerates
	// correctly (Flow B at dialog_service.py:1164-1205).
	rows, execErr := docEngine.RunSQL(ctx, tableName, sqlText, kbIDStrings(kbs), "json")
	if execErr != nil {
		common.Debug("SQL retrieval: initial execution failed, attempting repair",
			zap.Error(execErr))
		repaired, repairErr := repairSQLForExecutionError(
			ctx, chatModel, sysPrompt, tableName, question, execErr.Error(), engineName, fieldMap,
		)
		if repairErr != nil {
			return nil, fmt.Errorf("repair retrieval query: %w", repairErr)
		}
		// Re-apply the kb filter after the LLM-driven repair.
		if filtered, ok := addKBFilter(repaired, engineName, kbs); ok {
			repaired = filtered
		} else {
			return nil, ErrRetrievalArgument
		}
		sqlText = repaired
		rows, execErr = docEngine.RunSQL(ctx, tableName, repaired, kbIDStrings(kbs), "json")
		if execErr != nil {
			return nil, fmt.Errorf("execute repaired retrieval query: %w", execErr)
		}
	}
	if len(rows) == 0 {
		common.Debug("SQL retrieval: execution succeeded but returned 0 rows")
		// Empty result set; let vector retrieval try.
		return nil, nil
	}

	// Step 3 (Python parity): for non-aggregate SQL, check that the
	// result has source-citation columns (Flow A at
	// dialog_service.py:1211-1221). If missing, call the LLM to
	// rewrite the SQL with the right columns and retry once. If the
	// repair doesn't yield source columns, fall through to the
	// best-effort answer (matches Python's `returning best-effort
	// answer` log at line 1221).
	if !isAggregateSQL(sqlText) && !hasSourceColumns(rows) {
		common.Debug("SQL retrieval: result missing source columns; attempting repair")
		expectedCol := expectedDocNameColumn(engineName)
		repaired, repairErr := repairSQLForMissingColumns(
			ctx, chatModel, sysPrompt, tableName, question, sqlText, expectedCol, engineName, fieldMap,
		)
		if repairErr == nil && repaired != "" {
			// Re-apply the kb filter after the LLM-driven repair.
			if filtered, ok := addKBFilter(repaired, engineName, kbs); ok {
				repaired = filtered
			}
			repairedRows, repairedErr := docEngine.RunSQL(ctx, tableName, repaired, kbIDStrings(kbs), "json")
			if repairedErr == nil && len(repairedRows) > 0 && hasSourceColumns(repairedRows) {
				common.Debug("SQL retrieval: missing-columns repair succeeded",
					zap.String("sql", repaired))
				rows = repairedRows
				sqlText = repaired
			} else {
				common.Warn("SQL retrieval: missing-columns repair did not yield source columns; using best-effort answer",
					zap.String("sql", repaired))
			}
		} else if repairErr != nil {
			common.Warn("SQL retrieval: missing-columns repair failed; using best-effort answer",
				zap.Error(repairErr))
		}
	}

	// 4. Build the answer and reference from the rows. Mirrors Python's
	// `return {"answer": ..., "reference": {"chunks": ...,
	// "doc_aggs": ...}, "prompt": sys_prompt}` at dialog_service.py:1361
	// and 1377-1401. buildSQLReference handles all three branches:
	// primary (rows have source columns), aggregate secondary fetch,
	// and best-effort empty refs.
	answerStr, ref := s.buildSQLReference(
		ctx, docEngine, tableName, sqlText, rows,
		sysPrompt, engineName, kbs, fieldMap,
	)
	return map[string]interface{}{
		"answer":    answerStr,
		"reference": ref,
		"prompt":    sysPrompt,
	}, nil
}

// chatTableName returns the engine-specific SQL target name.
// Mirrors dialog_service.py:954-963. For Infinity with a single KB,
// validates the kb_id is a canonical UUID before interpolating
// (SQL injection guard matching _assert_valid_uuid at
// dialog_service.py:944-949).
func chatTableName(tenantID string, kbs []*entity.Knowledgebase, engineName string) string {

	if engineName == "infinity" && len(kbs) == 1 {
		if !isValidUUID(kbs[0].ID) {
			common.Warn("chatTableName: invalid Infinity dataset ID",
				zap.String("kb_id", kbs[0].ID))
			return ""
		}
		return fmt.Sprintf("multirag_%s_%s", tenantID, kbs[0].ID)
	}
	// Elasticsearch / OpenSearch / default: single index, kb_id in WHERE.
	return "multirag_" + tenantID
}

// isValidUUID returns true if s is a canonical UUID string (8-4-4-4-12
// hex format). Used to validate kb_id before SQL interpolation, matching
// Python's _assert_valid_uuid (dialog_service.py:944-949).
var uuidRe = regexp.MustCompile(`^[0-9a-fA-F]{8}(-?[0-9a-fA-F]{4}){3}-?[0-9a-fA-F]{12}$`)

func isValidUUID(s string) bool {
	if s == "" {
		return false
	}
	return uuidRe.MatchString(s)
}

// addKBFilter injects a validated kb_id WHERE filter into sqlText for
// ES / OS / OceanBase engines. Infinity is a no-op because the table
// name already encodes the KB scope. Mirrors dialog_service.py:992-1021.
//
// Returns the (possibly modified) SQL and a boolean indicating whether
// all kb_ids passed UUID validation. When validation fails, the SQL is
// returned unchanged — the engine will likely reject the un-filtered
// query, triggering the repair path (Python's `_assert_valid_uuid` raises
// ValueError, which `get_table`'s try/except catches and routes to the
// repair flow).
//
// If the SQL already has a WHERE clause with `kb_id =`, the filter is
// not duplicated. Otherwise a fresh WHERE is appended, or `kb_id = '...'
// AND` is prepended to an existing WHERE.
func addKBFilter(sqlText, engineName string, kbs []*entity.Knowledgebase) (string, bool) {
	if engineName == "infinity" || len(kbs) == 0 {
		return sqlText, true
	}

	// Validate all kb_ids as UUIDs.
	for _, kb := range kbs {
		if kb == nil || !isValidUUID(kb.ID) {
			return sqlText, false
		}
	}

	kbIDs := kbIDStrings(kbs)
	var kbFilter string
	if len(kbIDs) == 1 {
		kbFilter = fmt.Sprintf("kb_id = '%s'", kbIDs[0])
	} else {
		parts := make([]string, len(kbIDs))
		for i, kid := range kbIDs {
			parts[i] = fmt.Sprintf("kb_id = '%s'", kid)
		}
		kbFilter = "(" + strings.Join(parts, " OR ") + ")"
	}

	lower := strings.ToLower(sqlText)
	if !strings.Contains(lower, "where ") {
		// No WHERE clause: append one. Honor ORDER BY if present.
		if oIdx := strings.Index(lower, "order by"); oIdx >= 0 {
			sqlText = sqlText[:oIdx] + " WHERE " + kbFilter + "  order by " + sqlText[oIdx+len("order by"):]
		} else {
			sqlText += " WHERE " + kbFilter
		}
	} else if !strings.Contains(lower, "kb_id =") && !strings.Contains(lower, "kb_id=") {
		// Has WHERE but no kb_id: insert "kb_id = '...' AND" after WHERE.
		whereRe := regexp.MustCompile(`(?i)\bwhere\b `)
		sqlText = whereRe.ReplaceAllString(sqlText, "where "+kbFilter+" and ")
	}
	return sqlText, true
}

// generateSQL calls the chat model to produce a SQL SELECT.
// sysPrompt and userPrompt are pre-built by buildSQLPrompts and already
// carry engine-specific instructions (json_extract_string for Infinity/
// OceanBase, direct column access for ES/OS). Thin wrapper over
// chatForSQL.
func generateSQL(
	ctx context.Context,
	chatModel *models.ChatModel,
	sysPrompt, userPrompt string,
) (string, error) {
	return chatForSQL(ctx, chatModel, sysPrompt, userPrompt, "sql generation")
}

// buildSQLPrompts returns the (system, user) prompt pair for the
// active document engine, plus an optional row-count override SQL.
// The override is non-empty only for "how many rows in the dataset/
// table/spreadsheet/excel" questions, matching Python's
// row_count_override at dialog_service.py:1034 and 1063.
//
// engineName comes from docEngine.GetType() and is one of:
// "infinity", "oceanbase", "elasticsearch", "opensearch", or any
// other value (treated as the ES/OS default).
//
// Field names are sorted alphabetically for stable test output and
// to match the order-independent iteration of Python's dict.
func buildSQLPrompts(engineName, tableName, question string, fieldMap map[string]interface{}) (sysPrompt, userPrompt, overrideSQL string) {
	names := make([]string, 0, len(fieldMap))
	for k := range fieldMap {
		names = append(names, k)
	}
	sort.Strings(names)

	switch engineName {
	case "infinity":
		sysPrompt = infinitySQLSysPrompt
		bullets := strings.Builder{}
		for _, n := range names {
			bullets.WriteString("  - " + n + "\n")
		}
		userPrompt = fmt.Sprintf(
			infinitySQLUserPromptTemplate,
			tableName,
			strings.Join(names, ", "),
			strings.TrimRight(bullets.String(), "\n"),
			question,
		)
		if isRowCountQuestion(question) {
			overrideSQL = fmt.Sprintf("SELECT COUNT(*) AS rows FROM %s", tableName)
		}
	case "oceanbase":
		sysPrompt = oceanbaseSQLSysPrompt
		bullets := strings.Builder{}
		for _, n := range names {
			bullets.WriteString("  - " + n + "\n")
		}
		userPrompt = fmt.Sprintf(
			oceanbaseSQLUserPromptTemplate,
			tableName,
			strings.Join(names, ", "),
			strings.TrimRight(bullets.String(), "\n"),
			question,
		)
		if isRowCountQuestion(question) {
			overrideSQL = fmt.Sprintf("SELECT COUNT(*) AS rows FROM %s", tableName)
		}
	default:
		// Elasticsearch / OpenSearch / unknown — direct column access.
		sysPrompt = esSQLSysPrompt
		bullets := strings.Builder{}
		for _, n := range names {
			bullets.WriteString(fmt.Sprintf("  - %s (%v)\n", n, fieldMap[n]))
		}
		userPrompt = fmt.Sprintf(
			esSQLUserPromptTemplate,
			tableName,
			strings.TrimRight(bullets.String(), "\n"),
			question,
		)
	}
	return
}

// isRowCountQuestion returns true when the question is asking for a
// total row count of a dataset/table. Mirrors Python's
// is_row_count_question at dialog_service.py:1023-1028. Uses word-
// boundary regex (not Contains) to match the Python implementation.
var rowCountPhraseRe = regexp.MustCompile(`(?i)\b(how many rows|number of rows|row count)\b`)
var rowCountSubjectRe = regexp.MustCompile(`(?i)\b(dataset|table|spreadsheet|excel)\b`)

func isRowCountQuestion(q string) bool {
	q = strings.TrimSpace(q)
	if q == "" {
		return false
	}
	return rowCountPhraseRe.MatchString(q) && rowCountSubjectRe.MatchString(q)
}

// -----------------------------------------------------------------------
// Repair helpers (Python parity: dialog_service.py:1129-1205)
// -----------------------------------------------------------------------

// expectedDocNameColumn returns the column name the engine uses for
// the document name in source-citation joins. "docnm" for Infinity
// (no _kwd suffix), "docnm_kwd" for OceanBase / ES / OS / default.
// Mirrors dialog_service.py:965.
func expectedDocNameColumn(engineName string) string {
	if engineName == "infinity" {
		return "docnm"
	}
	return "docnm_kwd"
}

// hasSourceColumns reports whether the SQL result has the columns
// needed to build source citations: doc_id and (docnm OR docnm_kwd).
// Mirrors dialog_service.py:967-970. Returns false for empty rows
// (no schema to inspect).
func hasSourceColumns(rows []map[string]interface{}) bool {
	if len(rows) == 0 {
		return false
	}
	names := map[string]bool{}
	for k := range rows[0] {
		names[strings.ToLower(k)] = true
	}
	if !names["doc_id"] {
		return false
	}
	return names["docnm_kwd"] || names["docnm"]
}

// isAggregateSQL reports whether the SQL contains an aggregate
// function call (count, sum, avg, max, min, distinct). Mirrors
// dialog_service.py:972-974.
var aggregateFnRe = regexp.MustCompile(`(?i)\b(count|sum|avg|max|min|distinct)\s*\(`)

func isAggregateSQL(sqlText string) bool {
	return aggregateFnRe.MatchString(sqlText)
}

// sortedFieldNames returns the field_map keys in alphabetical order.
// Used to format prompt bullets deterministically (matches Python's
// dict-iteration order on small maps, and gives stable test output).
func sortedFieldNames(fieldMap map[string]interface{}) []string {
	names := make([]string, 0, len(fieldMap))
	for k := range fieldMap {
		names = append(names, k)
	}
	sort.Strings(names)
	return names
}

// buildMissingColumnsRepairPrompt returns the engine-specific user
// prompt for the missing-source-columns repair flow. The Infinity
// and OceanBase branches share the JSON-column template; ES and
// OpenSearch share the direct-column template. expectedCol is
// "docnm" for Infinity or "docnm_kwd" for everything else.
func buildMissingColumnsRepairPrompt(engineName, tableName, question, prevSQL, expectedCol string, fieldMap map[string]interface{}) string {
	isJSONEngine := engineName == "infinity" || engineName == "oceanbase"
	names := sortedFieldNames(fieldMap)
	bullets := strings.Builder{}
	if isJSONEngine {
		for _, n := range names {
			bullets.WriteString("  - " + n + "\n")
		}
		return fmt.Sprintf(
			infinityMissingColumnsRepairPromptTemplate,
			tableName,
			strings.TrimRight(bullets.String(), "\n"),
			question, prevSQL, expectedCol,
		)
	}
	// ES / OS: include types in bullets
	for _, n := range names {
		bullets.WriteString(fmt.Sprintf("  - %s (%v)\n", n, fieldMap[n]))
	}
	return fmt.Sprintf(
		esMissingColumnsRepairPromptTemplate,
		tableName,
		strings.TrimRight(bullets.String(), "\n"),
		question, prevSQL,
	)
}

// buildExecutionErrorRepairPrompt returns the engine-specific user
// prompt for the execution-error repair flow.
func buildExecutionErrorRepairPrompt(engineName, tableName, question, errMsg string, fieldMap map[string]interface{}) string {
	isJSONEngine := engineName == "infinity" || engineName == "oceanbase"
	names := sortedFieldNames(fieldMap)
	bullets := strings.Builder{}
	if isJSONEngine {
		for _, n := range names {
			bullets.WriteString("  - " + n + "\n")
		}
		return fmt.Sprintf(
			infinityExecutionErrorRepairPromptTemplate,
			tableName,
			strings.TrimRight(bullets.String(), "\n"),
			question, errMsg,
		)
	}
	for _, n := range names {
		bullets.WriteString(fmt.Sprintf("  - %s (%v)\n", n, fieldMap[n]))
	}
	return fmt.Sprintf(
		esExecutionErrorRepairPromptTemplate,
		tableName,
		strings.TrimRight(bullets.String(), "\n"),
		question, errMsg,
	)
}

// chatForSQL is the shared chat-model invocation for SQL generation
// and both repair flows. Returns the cleaned (normalized) SQL or an
// error. errPrefix is included in error messages to disambiguate
// which flow failed ("sql generation", "sql repair", etc.).
func chatForSQL(
	ctx context.Context,
	chatModel *models.ChatModel,
	sysPrompt, userPrompt, errPrefix string,
) (string, error) {
	if chatModel == nil || chatModel.ModelDriver == nil {
		return "", fmt.Errorf("nil chat model")
	}
	// Python uses 0.06 (dialog_service.py:1115) for all SQL LLM calls.
	// Match it for parity — 0.0 made the LLM deterministic but produced
	// SQL that diverged from the Python reference on some prompts.
	tempLow := 0.06
	cfg := &models.ChatConfig{
		Temperature: &tempLow,
	}
	modelName := ""
	if chatModel.ModelName != nil {
		modelName = *chatModel.ModelName
	}
	msgs := []models.Message{
		models.Message{Role: "system", Content: sysPrompt},
		models.Message{Role: "user", Content: userPrompt},
	}
	resp, err := chatModel.ModelDriver.ChatWithMessages(ctx,
		modelName, msgs, chatModel.APIConfig, cfg, nil,
	)
	if err != nil {
		return "", err
	}
	if resp == nil || resp.Answer == nil {
		return "", fmt.Errorf("%s: empty response", errPrefix)
	}
	cleaned := normalizeSQL(*resp.Answer)
	if cleaned == "" {
		return "", fmt.Errorf("%s: empty after normalize", errPrefix)
	}
	return cleaned, nil
}

// repairSQLForExecutionError calls the LLM to fix SQL that the engine
// refused to execute (syntax error, unknown column, etc.). Engine-
// specific user prompt keeps the right syntax (json_extract_string
// on Infinity, direct field access on ES).
func repairSQLForExecutionError(
	ctx context.Context,
	chatModel *models.ChatModel,
	sysPrompt, tableName, question, errMsg, engineName string,
	fieldMap map[string]interface{},
) (string, error) {
	userPrompt := buildExecutionErrorRepairPrompt(engineName, tableName, question, errMsg, fieldMap)
	return chatForSQL(ctx, chatModel, sysPrompt, userPrompt, "sql repair")
}

// repairSQLForMissingColumns calls the LLM to fix SQL whose result
// set is missing the source-citation columns (doc_id, expectedCol).
// expectedCol is "docnm" for Infinity or "docnm_kwd" for everything
// else — see expectedDocNameColumn.
func repairSQLForMissingColumns(
	ctx context.Context,
	chatModel *models.ChatModel,
	sysPrompt, tableName, question, prevSQL, expectedCol, engineName string,
	fieldMap map[string]interface{},
) (string, error) {
	userPrompt := buildMissingColumnsRepairPrompt(engineName, tableName, question, prevSQL, expectedCol, fieldMap)
	return chatForSQL(ctx, chatModel, sysPrompt, userPrompt, "sql missing-columns repair")
}

// normalizeSQL strips LLM artifacts from a SQL response. Mirrors the
// helper at dialog_service.py:976-990.
func normalizeSQL(s string) string {
	if s == "" {
		return ""
	}
	// Remove <think>...</think> blocks.
	thinkRe := regexp.MustCompile(`(?s)<think>.*?</think>`)
	s = thinkRe.ReplaceAllString(s, "")
	// Also strip Chinese reasoning markers (思考...) — some models
	// (notably Qwen) emit these instead of <think>. Mirrors
	// dialog_service.py:985: `re.sub(r"思考\n.*?\n", "", ...)`.
	chineseThinkRe := regexp.MustCompile(`(?s)思考\n.*?\n`)
	s = chineseThinkRe.ReplaceAllString(s, "")
	// Strip Markdown code fences.
	fenceRe := regexp.MustCompile("(?i)```(?:sql)?\\s*")
	s = fenceRe.ReplaceAllString(s, "")
	fenceEnd := regexp.MustCompile("```\\s*$")
	s = fenceEnd.ReplaceAllString(s, "")
	// Trim trailing semicolons (ES SQL parser doesn't like them) and
	// outer whitespace.
	s = strings.TrimSpace(s)
	s = strings.TrimRight(s, ";")
	return strings.TrimSpace(s)
}

// -----------------------------------------------------------------------
// Python parity helpers (dialog_service.py:56-59, 1238-1309, 1321-1365)
// -----------------------------------------------------------------------

// Redundant-space cleanup regexes. Mirrors
// common.string_utils.remove_redundant_spaces (string_utils.py:20-46).
// Pass 1: drop spaces after a "left boundary" character (parens, <, >).
// Pass 2: drop spaces before a "right boundary" character (parens, !).
var (
	redundantSpacePass1Re = regexp.MustCompile(`([^a-z0-9.,)>\x{ff08}]) +([^ ])`) // left boundary + space + non-space
	redundantSpacePass2Re = regexp.MustCompile(`([^ ]) +([^a-z0-9.,(<])`)         // non-space + space + right boundary
)

// removeRedundantSpaces ports common.string_utils.remove_redundant_spaces.
// Two-pass regex cleanup; both passes use case-insensitive matching.
func removeRedundantSpaces(s string) string {
	s = redundantSpacePass1Re.ReplaceAllString(s, "$1$2")
	s = redundantSpacePass2Re.ReplaceAllString(s, "$1$2")
	return s
}

// ISO timestamp stripping regex. Mirrors the cleanup at
// dialog_service.py:1309. Matches `T13:24:55|` or `T13:24:55.123Z|`.
var isoTimestampCellRe = regexp.MustCompile(`T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+Z)?\|`)

// stripISOTimestamps removes ISO-8601 timestamps that end a markdown
// table cell. Operates on the full joined rows string (not per-cell).
func stripISOTimestamps(rows string) string {
	return isoTimestampCellRe.ReplaceAllString(rows, "|")
}

// asAliasRe extracts the `AS alias` portion of a SQL column expression.
var asAliasRe = regexp.MustCompile(`(?i)\s+AS\s+([^\s,)]+)`)

// parenSuffixRe strips `/...` and Chinese-parenthesized suffixes from
// display names (matches the regex in dialog_service.py:1251, 1255, 1263,
// 1269, 1279). The CJK variant `（...）` is intentionally non-greedy
// and stops at the first nested `（` or `）`.
var parenSuffixRe = regexp.MustCompile(`(/.*|（[^（）]+）)`)

// cleanDisplay applies the Python suffix-cleanup regex to a display name.
func cleanDisplay(s string) string {
	return parenSuffixRe.ReplaceAllString(s, "")
}

// mapColumnName translates a raw SQL column name to a human-readable
// display name using the field_map. Mirrors
// dialog_service.py:1238-1280 exactly. Algorithm:
//  1. Special case: literal "count(star)" → "COUNT(*)".
//  2. Try to extract `AS alias`; if alias is in fieldMap, return its
//     cleaned display value (exact, then case-insensitive, then alias
//     unchanged).
//  3. No AS: try fieldMap[colName] exact, then case-insensitive.
//  4. Still no match: bulk-replace each fieldMap key with its display
//     value in the raw column name (handles bare json_extract_string
//     expressions without AS).
func mapColumnName(colName string, fieldMap map[string]interface{}) string {
	if strings.EqualFold(colName, "count(star)") {
		return "COUNT(*)"
	}
	if m := asAliasRe.FindStringSubmatch(colName); len(m) >= 2 {
		alias := strings.Trim(m[1], `"'`)
		if disp, ok := fieldMap[alias]; ok {
			return cleanDisplay(fmt.Sprintf("%v", disp))
		}
		for k, v := range fieldMap {
			if strings.EqualFold(k, alias) {
				return cleanDisplay(fmt.Sprintf("%v", v))
			}
		}
		return alias
	}
	if disp, ok := fieldMap[colName]; ok {
		return cleanDisplay(fmt.Sprintf("%v", disp))
	}
	colLower := strings.ToLower(colName)
	for k, v := range fieldMap {
		if strings.ToLower(k) == colLower {
			return cleanDisplay(fmt.Sprintf("%v", v))
		}
	}
	result := colName
	for k, v := range fieldMap {
		result = strings.ReplaceAll(result, k, fmt.Sprintf("%v", v))
	}
	return cleanDisplay(result)
}

// chunkKBIDForDoc resolves the kb_id for a citation chunk. Mirrors
// dialog_service.py:56-59. Single-kb queries use the chat's known
// kb_id; multi-kb queries read it from the row.
func chunkKBIDForDoc(rowDict map[string]interface{}, kbIDs []string, docID interface{}) string {
	if len(kbIDs) == 1 {
		return kbIDs[0]
	}
	if v, ok := rowDict["kb_id"]; ok && v != nil && v != "" {
		return fmt.Sprintf("%v", v)
	}
	if v, ok := rowDict["kb_id_kwd"]; ok && v != nil && v != "" {
		return fmt.Sprintf("%v", v)
	}
	return ""
}

// cleanCellValue renders one cell value: replaces "None" with a space
// then runs the redundant-space cleanup. Mirrors dialog_service.py:1298.
func cleanCellValue(v interface{}) string {
	s := fmt.Sprintf("%v", v)
	s = strings.ReplaceAll(s, "None", " ")
	return removeRedundantSpaces(s)
}

// extractSourceColumnIndexes returns, for a set of SQL result rows,
// parallel slices of column indices that match `doc_id`,
// `docnm_kwd`/`docnm`, and `kb_id`/`kb_id_kwd` (case-insensitive). Also
// returns the full sorted column-name list. The Go RunSQL result is
// already keyed by column name; this helper derives a positional view
// (sorted alphabetically for stable iteration) that mirrors Python's
// `enumerate(tbl["columns"])`.
func extractSourceColumnIndexes(rows []map[string]interface{}) (docIDIdx, docNameIdx, kbIDIdx []int, columns []string) {
	if len(rows) == 0 {
		return
	}
	for k := range rows[0] {
		columns = append(columns, k)
	}
	sort.Strings(columns)
	for i, c := range columns {
		switch strings.ToLower(c) {
		case "doc_id":
			docIDIdx = append(docIDIdx, i)
		case "docnm_kwd", "docnm":
			docNameIdx = append(docNameIdx, i)
		case "kb_id", "kb_id_kwd":
			kbIDIdx = append(kbIDIdx, i)
		}
	}
	return
}

// WHERE-clause extraction for the aggregate secondary fetch.
// Mirrors dialog_service.py:1321.
var whereClauseRe = regexp.MustCompile(`(?i)\bwhere\b(.+?)(?:\bgroup by\b|\border by\b|\blimit\b|$)`)

// limitClauseRe detects whether a SQL already has a LIMIT clause.
var limitClauseRe = regexp.MustCompile(`(?i)\blimit\b`)

// buildChunkFetchSQL extracts the WHERE clause from the original SQL
// and constructs a secondary SQL to fetch source chunks. Mirrors
// dialog_service.py:1327-1331. Returns ("", false) when no WHERE is
// present. The `multiKB` flag controls whether `kb_id` is included
// in the SELECT list (single-kb queries don't need it because the
// caller already knows the kb_id).
func buildChunkFetchSQL(originalSQL, tableName, expectedCol string, multiKB bool) (string, bool) {
	m := whereClauseRe.FindStringSubmatch(originalSQL)
	if len(m) < 2 {
		return "", false
	}
	where := strings.TrimSpace(m[1])
	kbCol := ""
	if multiKB {
		kbCol = ", kb_id"
	}
	sql := fmt.Sprintf("select doc_id, %s%s from %s where %s",
		expectedCol, kbCol, tableName, where)
	if !limitClauseRe.MatchString(sql) {
		sql += " limit 20"
	}
	return sql, true
}

// toIfaceSlice converts a []map[string]interface{} to []interface{} for
// the call-site contract at async_chat.go:334, which type-asserts
// `reference["chunks"].([]map[string]interface{})`.
func toIfaceSlice(maps []map[string]interface{}) []interface{} {
	out := make([]interface{}, len(maps))
	for i, m := range maps {
		out[i] = m
	}
	return out
}

// -----------------------------------------------------------------------
// Aggregate secondary fetch (dialog_service.py:1311-1367)
// -----------------------------------------------------------------------

// fetchAggregateChunks runs the secondary "select doc_id, docnm[, kb_id]
// from <table> where <extracted_where> [limit 20]" query and uses the
// result to build chunks and doc_aggs. Mirrors the aggregate path in
// dialog_service.py:1311-1365.
//
// Returns (nil, nil) when the secondary fetch should be skipped or
// fails. Skips on Infinity multi-KB (RunSQL rejects), on missing WHERE
// clause, and on engine errors — all matching Python's try/except
// semantics at dialog_service.py:1333-1364.
func (s *ChatPipelineService) fetchAggregateChunks(
	ctx context.Context,
	docEngine engine.DocEngine,
	tableName, originalSQL, expectedCol string,
	kbIDs []string,
) (chunks []map[string]interface{}, docAggs []map[string]interface{}) {
	multiKB := len(kbIDs) > 1

	// Infinity's RunSQL rejects multi-KB (see infinity/sql.go:63-65).
	// Python's add_kb_filter is a no-op for Infinity, so this branch is
	// never exercised in Python either. Skip explicitly to avoid a
	// hard error.
	if multiKB && expectedCol == "docnm" {
		common.Debug("SQL retrieval: skipping aggregate secondary fetch on Infinity multi-KB",
			zap.Strings("kb_ids", kbIDs))
		return nil, nil
	}

	chunksSQL, ok := buildChunkFetchSQL(originalSQL, tableName, expectedCol, multiKB)
	if !ok {
		common.Debug("SQL retrieval: aggregate secondary fetch skipped (no WHERE clause)",
			zap.String("sql", originalSQL))
		return nil, nil
	}

	rows, err := docEngine.RunSQL(ctx, tableName, chunksSQL, kbIDs, "json")
	if err != nil {
		common.Warn("SQL retrieval: aggregate secondary fetch failed",
			zap.String("sql", chunksSQL), zap.Error(err))
		return nil, nil
	}
	if len(rows) == 0 {
		return nil, nil
	}

	docIDIdx, docNameIdx, kbIDIdx, columns := extractSourceColumnIndexes(rows)
	if len(docIDIdx) == 0 || len(docNameIdx) == 0 {
		common.Warn("SQL retrieval: aggregate secondary fetch missing source columns",
			zap.Any("columns", columns))
		return nil, nil
	}

	chunks = make([]map[string]interface{}, 0, len(rows))
	docAggMap := map[string]map[string]interface{}{}
	for _, r := range rows {
		docID := r[columns[docIDIdx[0]]]
		docName := r[columns[docNameIdx[0]]]
		chunk := map[string]interface{}{"doc_id": docID, "docnm_kwd": docName}
		kid := chunkKBIDForDoc(r, kbIDs, docID)
		if kid == "" && len(kbIDIdx) > 0 {
			if v := r[columns[kbIDIdx[0]]]; v != nil && v != "" {
				kid = fmt.Sprintf("%v", v)
			}
		}
		if kid != "" {
			chunk["kb_id"] = kid
		}
		chunks = append(chunks, chunk)

		// doc_aggs aggregation: group by doc_id, count occurrences,
		// first-seen doc_name wins.
		if entry, ok := docAggMap[fmt.Sprintf("%v", docID)]; ok {
			entry["count"] = entry["count"].(int) + 1
		} else {
			docAggMap[fmt.Sprintf("%v", docID)] = map[string]interface{}{
				"doc_name": docName,
				"count":    1,
			}
		}
	}

	docAggs = make([]map[string]interface{}, 0, len(docAggMap))
	for did, d := range docAggMap {
		docAggs = append(docAggs, map[string]interface{}{
			"doc_id":   did,
			"doc_name": d["doc_name"],
			"count":    d["count"],
		})
	}
	common.Debug("SQL retrieval: aggregate secondary fetch produced chunks",
		zap.Int("chunks", len(chunks)),
		zap.Int("doc_aggs", len(docAggs)))
	return chunks, docAggs
}

// -----------------------------------------------------------------------
// Answer + reference assembly (replaces renderSQLAnswer)
// -----------------------------------------------------------------------

// buildSQLReference renders the Markdown table answer and assembles
// the reference (chunks + doc_aggs) for a SQL retrieval result. Mirrors
// dialog_service.py:1282-1401.
//
// Three branches match Python:
//  1. hasSrc: rows themselves carry doc_id + docnm*. Build chunks/doc_aggs
//     from the rows directly. (Python L1369-1401.)
//  2. isAggregateSQL: source columns missing. Run a secondary fetch to
//     build chunks/doc_aggs; preserve the rendered table as the answer.
//     (Python L1311-1367.)
//  3. Non-aggregate missing source: best-effort answer with empty refs.
//     (Python L1367.)
//
// Scalar shortcut: when the result is a single-cell (1 row, 1 column),
// return the value directly without a table — matches the previous
// renderSQLAnswer behavior and the Python non-aggregate path's
// one-cell edge case.
func (s *ChatPipelineService) buildSQLReference(
	ctx context.Context,
	docEngine engine.DocEngine,
	tableName, originalSQL string,
	rows []map[string]interface{},
	sysPrompt, engineName string,
	kbs []*entity.Knowledgebase,
	fieldMap map[string]interface{},
) (string, map[string]interface{}) {
	if len(rows) == 0 {
		return "No results.", map[string]interface{}{
			"chunks":   []map[string]interface{}{},
			"doc_aggs": []interface{}{},
			"total":    0,
		}
	}

	// Scalar shortcut — matches the previous renderSQLAnswer behavior.
	if len(rows) == 1 && len(rows[0]) == 1 {
		for _, v := range rows[0] {
			return cleanCellValue(v), map[string]interface{}{
				"chunks":   []map[string]interface{}{},
				"doc_aggs": []interface{}{},
				"total":    1,
			}
		}
	}

	kbIDs := kbIDStrings(kbs)
	docIDIdx, docNameIdx, kbIDIdx, columns := extractSourceColumnIndexes(rows)
	expectedCol := expectedDocNameColumn(engineName)
	hasSrc := len(docIDIdx) > 0 && len(docNameIdx) > 0

	// Build the set of "display column" indices (everything except
	// doc_id, docnm*, kb_id*). Python uses set subtraction at
	// dialog_service.py:1232.
	exclude := map[int]bool{}
	for _, i := range docIDIdx {
		exclude[i] = true
	}
	for _, i := range docNameIdx {
		exclude[i] = true
	}
	for _, i := range kbIDIdx {
		exclude[i] = true
	}
	displayCols := make([]int, 0, len(columns))
	for i := range columns {
		if !exclude[i] {
			displayCols = append(displayCols, i)
		}
	}

	// --- Header ---
	var header strings.Builder
	header.WriteString("|")
	for _, i := range displayCols {
		header.WriteString(mapColumnName(columns[i], fieldMap))
		header.WriteString("|")
	}
	if hasSrc {
		header.WriteString("Source|")
	}

	// --- Separator (Python L1285) ---
	sep := strings.Repeat("|------", len(displayCols)) + "|"
	if hasSrc {
		sep += "------|"
	}

	// --- Body rows + ##N$$ citation markers ---
	bodyRows := make([]string, 0, len(rows))
	for rowIdx, r := range rows {
		var cells strings.Builder
		cells.WriteString("|")
		for _, i := range displayCols {
			cells.WriteString(cleanCellValue(r[columns[i]]))
			cells.WriteString("|")
		}
		if hasSrc {
			cells.WriteString(fmt.Sprintf(" ##%d$$|", rowIdx))
		}
		// Skip rows that are entirely empty/whitespace (Python's
		// `if re.sub(r"[ |]+", "", row_str)` filter at L1303).
		rowStr := cells.String()
		if strings.TrimSpace(strings.ReplaceAll(strings.ReplaceAll(rowStr, "|", ""), " ", "")) != "" {
			bodyRows = append(bodyRows, rowStr)
		}
	}
	rowsJoined := stripISOTimestamps(strings.Join(bodyRows, "\n"))

	answer := strings.Join([]string{header.String(), sep, rowsJoined}, "\n")

	// --- Reference: chunks + doc_aggs ---
	ref := map[string]interface{}{
		"chunks":   []map[string]interface{}{},
		"doc_aggs": []interface{}{},
		"total":    len(rows),
	}

	if hasSrc {
		// Primary path — build chunks and doc_aggs from rows.
		chunks := make([]map[string]interface{}, 0, len(rows))
		docAggMap := map[string]map[string]interface{}{}
		for _, r := range rows {
			did := r[columns[docIDIdx[0]]]
			dn := r[columns[docNameIdx[0]]]
			entry := map[string]interface{}{"doc_id": did, "docnm_kwd": dn}
			if kid := chunkKBIDForDoc(r, kbIDs, did); kid != "" {
				entry["kb_id"] = kid
			} else if len(kbIDIdx) > 0 {
				if v := r[columns[kbIDIdx[0]]]; v != nil && v != "" {
					entry["kb_id"] = fmt.Sprintf("%v", v)
				}
			}
			chunks = append(chunks, entry)

			docIDKey := fmt.Sprintf("%v", did)
			if e, ok := docAggMap[docIDKey]; ok {
				e["count"] = e["count"].(int) + 1
			} else {
				docAggMap[docIDKey] = map[string]interface{}{
					"doc_name": dn,
					"count":    1,
				}
			}
		}
		docAggs := make([]map[string]interface{}, 0, len(docAggMap))
		for did, d := range docAggMap {
			docAggs = append(docAggs, map[string]interface{}{
				"doc_id":   did,
				"doc_name": d["doc_name"],
				"count":    d["count"],
			})
		}
		ref["chunks"] = formatReferenceChunks(map[string]any{"chunks": chunks})
		ref["doc_aggs"] = docAggs
		return answer, ref
	}

	// Source columns missing — try the aggregate secondary fetch.
	if isAggregateSQL(originalSQL) {
		chunks, docAggs := s.fetchAggregateChunks(ctx, docEngine, tableName, originalSQL, expectedCol, kbIDs)
		if len(chunks) > 0 {
			ref["chunks"] = formatReferenceChunks(map[string]any{"chunks": chunks})
			ref["doc_aggs"] = docAggs
		}
		return answer, ref
	}

	// Non-aggregate, no source columns: best-effort empty refs.
	common.Debug("SQL retrieval: non-aggregate SQL missing source columns; returning best-effort answer")
	return answer, ref
}

func kbTenantIDStrings(kbs []*entity.Knowledgebase) []string {
	if len(kbs) == 0 {
		return nil
	}
	seen := make(map[string]struct{})
	out := make([]string, 0, len(kbs))
	for _, kb := range kbs {
		if kb == nil {
			continue
		}
		if kb.TenantID != "" {
			if _, ok := seen[kb.TenantID]; !ok {
				seen[kb.TenantID] = struct{}{}
				out = append(out, kb.TenantID)
			}
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

func kbIDStrings(kbs []*entity.Knowledgebase) []string {
	if len(kbs) == 0 {
		return nil
	}
	out := make([]string, 0, len(kbs))
	for _, kb := range kbs {
		if kb == nil {
			continue
		}
		if kb.ID != "" {
			out = append(out, kb.ID)
		}
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

var internetTruthyStrings = map[string]bool{"true": true, "1": true, "yes": true, "on": true}
var internetFalsyStrings = map[string]bool{"false": true, "0": true, "no": true, "off": true, "": true}

// normalizeInternetFlag is the Go port of Python's
// _normalize_internet_flag (dialog_service.py:108-119). Three-state
// return matches Python: *true → explicit truthy, *false → explicit
// falsy, nil → couldn't interpret (Python's `return None`). The caller
// decides what to do with nil — _should_use_web_search treats it as
// "not enabled," so shouldUseWebSearch below only returns true when
// the normalized result is explicitly true.
//
// Accepted inputs (mirroring Python):
//   - bool: returned as-is
//   - int / int64 / float64 with value 0 or 1: coerced to bool
//   - string (case-insensitive, trimmed): "true"/"1"/"yes"/"on" → true;
//     "false"/"0"/"no"/"off"/"" → false
//   - everything else (nil, slices, maps, other numeric values,
//     unrecognized strings, complex, etc.) → nil
func normalizeInternetFlag(v interface{}) *bool {
	switch x := v.(type) {
	case bool:
		return &x
	case string:
		s := strings.ToLower(strings.TrimSpace(x))
		if internetTruthyStrings[s] {
			t := true
			return &t
		}
		if internetFalsyStrings[s] {
			f := false
			return &f
		}
	case int:
		if x == 0 || x == 1 {
			b := x == 1
			return &b
		}
	case int64:
		if x == 0 || x == 1 {
			b := x == 1
			return &b
		}
	case float64:
		if x == 0 || x == 1 {
			b := x == 1
			return &b
		}
	}
	return nil
}

// shouldUseWebSearch returns true if web search should be enabled.
// Mirrors Python's _should_use_web_search (dialog_service.py:122-126):
// Tavily key must be present on chat.PromptConfig AND the internet
// flag must normalize to explicit true.
//
// The second parameter takes the raw internet value (typically
// kwargs["internet"] at the call site) — same shape as Python's
// `_should_use_web_search(chat.prompt_config, kwargs.get("internet"))`.
func (s *ChatPipelineService) shouldUseWebSearch(chat *entity.Chat, internet interface{}) bool {
	if chat.PromptConfig == nil {
		return false
	}
	tavilyKey, _ := chat.PromptConfig["tavily_api_key"].(string)
	if tavilyKey == "" {
		return false
	}
	normalized := normalizeInternetFlag(internet)
	return normalized != nil && *normalized
}

func tokenizeText(text string) string {
	// Collapse multiple whitespaces and split.
	ws := regexp.MustCompile(`\s+`)
	text = ws.ReplaceAllString(text, " ")
	// Convert to lowercase for tokenization.
	return strings.ToLower(text)
}

func splitFileAttachments(files interface{}, raw bool) (textAttachments []string, imageAttachments []string) {
	var texts []string
	var images []string

	if raw {
		// Mirrors Python raw=True: FileService.get_files already
		// separated images; only non-image content arrives here.
		switch v := files.(type) {
		case []string:
			for _, f := range v {
				f = strings.TrimSpace(f)
				if f != "" {
					texts = append(texts, f)
				}
			}
		case []interface{}:
			for _, f := range v {
				if s, ok := f.(string); ok {
					s = strings.TrimSpace(s)
					if s != "" {
						texts = append(texts, s)
					}
				}
			}
		}
		return texts, images
	}

	// raw=false: split by "data:" prefix.
	process := func(f string) {
		f = strings.TrimSpace(f)
		if f == "" {
			return
		}
		if strings.HasPrefix(f, "data:") {
			images = append(images, f)
		} else {
			texts = append(texts, f)
		}
	}
	switch v := files.(type) {
	case []string:
		for _, f := range v {
			process(f)
		}
	case []interface{}:
		for _, f := range v {
			if s, ok := f.(string); ok {
				process(s)
			}
		}
	}
	return texts, images
}

// parseFileDicts attempts to parse files as a list of file-dict maps
// (the Python-compatible format from messages[-1]["files"]).
// Returns the parsed slice and true on success.
func parseFileDicts(files interface{}) ([]map[string]interface{}, bool) {
	switch v := files.(type) {
	case []map[string]interface{}:
		if len(v) == 0 {
			return nil, false
		}
		// Verify the first element has a recognizable file-dict key.
		if _, ok := v[0]["id"]; ok {
			return v, true
		}
		return nil, false
	case []interface{}:
		if len(v) == 0 {
			return nil, false
		}
		// Check if the first element is a map with file-dict keys.
		if m, ok := v[0].(map[string]interface{}); ok {
			if _, hasID := m["id"]; hasID {
				result := make([]map[string]interface{}, len(v))
				for i, item := range v {
					if m2, mok := item.(map[string]interface{}); mok {
						result[i] = m2
					} else {
						return nil, false
					}
				}
				return result, true
			}
		}
	}
	return nil, false
}
