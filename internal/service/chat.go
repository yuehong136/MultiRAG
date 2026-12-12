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
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"github.com/google/uuid"
	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
)

// ChatService chat service
type ChatService struct {
	chatDAO       *dao.ChatDAO
	kbDAO         *dao.KnowledgebaseDAO
	userTenantDAO *dao.UserTenantDAO
	tenantDAO     *dao.TenantDAO
}

// NewChatService create chat service
func NewChatService() *ChatService {
	return &ChatService{
		chatDAO:       dao.NewChatDAO(),
		kbDAO:         dao.NewKnowledgebaseDAO(),
		userTenantDAO: dao.NewUserTenantDAO(),
		tenantDAO:     dao.NewTenantDAO(),
	}
}

// ChatWithKBNames chat with knowledge base names
type ChatWithKBNames struct {
	*entity.Chat
	KBNames    []string `json:"kb_names"`
	DatasetIDs []string `json:"dataset_ids"`
}

// ListChatsResponse list chats response
type ListChatsResponse struct {
	Total int64              `json:"total"`
	Chats []*ChatWithKBNames `json:"chats"`
}

// ListChats list chats for a user
func (s *ChatService) ListChats(userID, status, keywords string, page, pageSize int, orderby string, desc bool) (*ListChatsResponse, error) {
	// Only active chats in the caller's own or joined workspaces may appear.
	tenantIDs, err := s.userTenantDAO.GetTenantIDsByUserID(userID)
	if err != nil {
		return nil, err
	}
	chats, total, err := s.chatDAO.ListByTenantIDs(tenantIDs, userID, page, pageSize, orderby, desc, keywords)
	if err != nil {
		return nil, err
	}

	// Enrich with knowledge base names
	chatsWithKBNames := make([]*ChatWithKBNames, 0, len(chats))
	for _, chat := range chats {
		kbNames, datasetIDs := s.getDatasetNamesAndIDs(chat.KBIDs)
		chatsWithKBNames = append(chatsWithKBNames, &ChatWithKBNames{
			Chat:       chat,
			KBNames:    kbNames,
			DatasetIDs: datasetIDs,
		})
	}

	return &ListChatsResponse{
		Chats: chatsWithKBNames, Total: total,
	}, nil
}

// getDatasetNamesAndIDs gets knowledge base names by IDs
func (s *ChatService) getDatasetNamesAndIDs(kbIDs entity.JSONSlice) ([]string, []string) {
	var names = make([]string, 0, len(kbIDs))
	var ids = make([]string, 0, len(kbIDs))
	for _, kbID := range kbIDs {
		kbIDStr, ok := kbID.(string)
		if !ok {
			continue
		}
		kb, err := s.kbDAO.GetByID(kbIDStr)
		if err != nil || kb == nil {
			continue
		}
		// Only include valid KBs
		if kb.Status != nil && *kb.Status == "1" {
			names = append(names, kb.Name)
			ids = append(ids, kbIDStr)
		}
	}
	return names, ids
}

// ParameterConfig parameter configuration in prompt_config
type ParameterConfig struct {
	Key      string `json:"key"`
	Optional bool   `json:"optional"`
}

// PromptConfig prompt configuration
type PromptConfig struct {
	System            *string                `json:"system"`
	Prologue          *string                `json:"prologue"`
	Parameters        []ParameterConfig      `json:"parameters"`
	EmptyResponse     *string                `json:"empty_response"`
	TavilyAPIKey      string                 `json:"tavily_api_key,omitempty"`
	Keyword           *bool                  `json:"keyword,omitempty"`
	Quote             *bool                  `json:"quote,omitempty"`
	Reasoning         *bool                  `json:"reasoning,omitempty"`
	RefineMultiturn   *bool                  `json:"refine_multiturn,omitempty"`
	TocEnhance        *bool                  `json:"toc_enhance,omitempty"`
	TTS               *bool                  `json:"tts,omitempty"`
	UseKG             *bool                  `json:"use_kg,omitempty"`
	CrossLanguages    []string               `json:"cross_languages,omitempty"`
	ReferenceMetadata map[string]interface{} `json:"reference_metadata,omitempty"`
}

const (
	pyDefaultSystemPrompt = "You are an intelligent assistant. Please summarize the content of the dataset to answer the question. " +
		"Please list the data in the dataset and answer in detail. " +
		"When all dataset content is irrelevant to the question, your answer must include the sentence " +
		`"The answer you are looking for is not found in the dataset!" ` +
		"Answers need to consider chat history.\n" +
		"      Here is the knowledge base:\n" +
		"      {knowledge}\n" +
		"      The above is the knowledge base."

	pyDefaultPrologue      = "Hi! I'm your assistant. What can I do for you?"
	pyDefaultEmptyResponse = "Sorry! No relevant content was found in the knowledge base!"
)

// applyPromptDefaults replaces missing keys with default values
func applyPromptDefaults(p *PromptConfig) {
	if p.System == nil || *p.System == "" {
		s := pyDefaultSystemPrompt
		p.System = &s
	}
	if p.Prologue == nil {
		s := pyDefaultPrologue
		p.Prologue = &s
	}
	if p.Parameters == nil {
		p.Parameters = []ParameterConfig{{Key: "knowledge", Optional: false}}
	}
	if p.EmptyResponse == nil {
		s := pyDefaultEmptyResponse
		p.EmptyResponse = &s
	}
	if p.Quote == nil {
		t := true
		p.Quote = &t
	}
	if p.RefineMultiturn == nil {
		t := true
		p.RefineMultiturn = &t
	}
	if p.TTS == nil {
		f := false
		p.TTS = &f
	}
}

var ErrInvalidChatTopK = errors.New("top_k must be an integer between 1 and 2048")

// ChatTopK reserves zero for an omitted field. A provided null or zero is invalid.
type ChatTopK int64

func (k *ChatTopK) UnmarshalJSON(raw []byte) error {
	var value int64
	if err := json.Unmarshal(raw, &value); err != nil || value < 1 || value > 10000 {
		return ErrInvalidChatTopK
	}
	*k = ChatTopK(value)
	return nil
}

// SetDialogRequest set chat request
type SetDialogRequest struct {
	DialogID               string                 `json:"dialog_id,omitempty"`
	Name                   string                 `json:"name,omitempty"`
	Description            string                 `json:"description,omitempty"`
	Icon                   string                 `json:"icon,omitempty"`
	TopN                   int64                  `json:"top_n,omitempty"`
	TopK                   ChatTopK               `json:"top_k,omitempty"`
	RerankID               string                 `json:"rerank_id,omitempty"`
	SimilarityThreshold    float64                `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight float64                `json:"vector_similarity_weight,omitempty"`
	LLMSetting             map[string]interface{} `json:"llm_setting,omitempty"`
	MetaDataFilter         map[string]interface{} `json:"meta_data_filter,omitempty"`
	PromptConfig           *PromptConfig          `json:"prompt_config" binding:"required"`
	KBIDs                  []string               `json:"kb_ids,omitempty"`
	LLMID                  string                 `json:"llm_id,omitempty"`
}

// SetDialogResponse set chat response
type SetDialogResponse struct {
	*entity.Chat
	KBNames []string `json:"kb_names"`
}

// SetDialog create or update a chat
func (s *ChatService) SetDialog(userID string, req *SetDialogRequest) (*SetDialogResponse, error) {
	// Determine if this is a create or update operation
	isCreate := req.DialogID == ""

	// Validate and process name
	name := req.Name
	if name == "" {
		name = "New Chat"
	}

	// Validate name type and content
	if strings.TrimSpace(name) == "" {
		return nil, errors.New("Chat name can't be empty")
	}

	// Check name length (UTF-8 byte length)
	if len(name) > 255 {
		return nil, fmt.Errorf("Chat name length is %d which is larger than 255", len(name))
	}

	name = strings.TrimSpace(name)

	// An omitted setting must not overwrite a concurrent update. Unchanged
	// values from older forms are accepted but excluded from the SQL update.
	tenantID := userID
	topK := int64(req.TopK)
	writeTopK := topK != 0
	if !isCreate {
		current, err := s.getOwnedValidChat(userID, req.DialogID)
		if err != nil {
			return nil, err
		}
		if topK == current.TopK && topK > 2048 && topK <= 10000 {
			writeTopK = false
		}
	}
	if !writeTopK {
		topK = 1024
	} else if topK < 1 || topK > 2048 {
		return nil, ErrInvalidChatTopK
	}

	// For create: check for duplicate names and generate unique name
	if isCreate {
		existingNames, err := s.chatDAO.GetExistingNames(tenantID, "1")
		if err != nil {
			return nil, err
		}

		// Check if name exists (case-insensitive)
		nameLower := strings.ToLower(name)
		for _, existing := range existingNames {
			if strings.ToLower(existing) == nameLower {
				// Generate unique name
				name = s.generateUniqueName(name, existingNames)
				break
			}
		}
	}

	// Set default values
	description := req.Description
	if description == "" {
		description = "A helpful chat"
	}

	topN := req.TopN
	if topN == 0 {
		topN = 6
	}

	rerankID := req.RerankID

	similarityThreshold := req.SimilarityThreshold
	if similarityThreshold == 0 {
		similarityThreshold = 0.1
	}

	vectorSimilarityWeight := req.VectorSimilarityWeight
	if vectorSimilarityWeight == 0 {
		vectorSimilarityWeight = 0.3
	}

	llmSetting := entity.JSONMap(req.LLMSetting)
	if llmSetting == nil {
		llmSetting = make(map[string]interface{})
	}

	metaDataFilter := entity.JSONMap(req.MetaDataFilter)
	if metaDataFilter == nil {
		metaDataFilter = make(map[string]interface{})
	}

	promptConfig := req.PromptConfig

	// Process kb_ids
	kbIDs := req.KBIDs
	if kbIDs == nil {
		kbIDs = []string{}
	}

	// Apply default prompt config on create only
	if isCreate {
		applyPromptDefaults(promptConfig)
	}

	// Set default parameters for datasets with knowledge retrieval
	// Check if parameters is missing or empty and kb_ids is provided
	if len(kbIDs) > 0 && (promptConfig.Parameters == nil || len(promptConfig.Parameters) == 0) {
		// Check if system prompt uses {knowledge} placeholder
		if promptConfig.System != nil && strings.Contains(*promptConfig.System, "{knowledge}") {
			promptConfig.Parameters = []ParameterConfig{
				{Key: "knowledge", Optional: false},
			}
		}
	}

	// For update: validate that {knowledge} is not used when no KBs or Tavily
	if !isCreate {
		if len(kbIDs) == 0 && promptConfig.TavilyAPIKey == "" &&
			promptConfig.System != nil && strings.Contains(*promptConfig.System, "{knowledge}") {
			return nil, errors.New("Please remove `{knowledge}` in system prompt since no dataset / Tavily used here")
		}
	}

	// Validate parameters
	for _, p := range promptConfig.Parameters {
		if p.Optional {
			continue
		}
		placeholder := fmt.Sprintf("{%s}", p.Key)
		if promptConfig.System == nil || !strings.Contains(*promptConfig.System, placeholder) {
			return nil, fmt.Errorf("Parameter '%s' is not used", p.Key)
		}
	}

	// Check knowledge bases and their embedding models
	if len(kbIDs) > 0 {
		kbs, err := s.kbDAO.GetByIDs(kbIDs)
		if err != nil {
			return nil, err
		}

		// Check if all KBs use the same embedding model
		var embdID string
		for i, kb := range kbs {
			if i == 0 {
				embdID = kb.EmbdID
			} else {
				// Extract base model name (remove vendor suffix)
				embdBase := s.splitModelNameAndFactory(embdID)
				kbEmbdBase := s.splitModelNameAndFactory(kb.EmbdID)
				if embdBase != kbEmbdBase {
					return nil, fmt.Errorf("Datasets use different embedding models: %v", getEmbdIDs(kbs))
				}
			}
		}
	}

	// Get LLM ID (use tenant's default if not provided)
	llmID := req.LLMID
	if llmID == "" {
		tenant, err := s.tenantDAO.GetByID(tenantID)
		if err != nil {
			return nil, errors.New("Tenant not found")
		}
		llmID = tenant.LLMID
	}

	// Convert prompt config to JSONMap
	promptConfigMap := entity.JSONMap{}
	if promptConfig.System != nil && *promptConfig.System != "" {
		promptConfigMap["system"] = *promptConfig.System
	}
	if promptConfig.Prologue != nil {
		promptConfigMap["prologue"] = *promptConfig.Prologue
	}
	if promptConfig.EmptyResponse != nil {
		promptConfigMap["empty_response"] = *promptConfig.EmptyResponse
	}
	if promptConfig.Quote != nil {
		promptConfigMap["quote"] = *promptConfig.Quote
	}
	if promptConfig.RefineMultiturn != nil {
		promptConfigMap["refine_multiturn"] = *promptConfig.RefineMultiturn
	}
	if promptConfig.TTS != nil {
		promptConfigMap["tts"] = *promptConfig.TTS
	}
	if promptConfig.Keyword != nil {
		promptConfigMap["keyword"] = *promptConfig.Keyword
	}
	if promptConfig.Reasoning != nil {
		promptConfigMap["reasoning"] = *promptConfig.Reasoning
	}
	if promptConfig.TocEnhance != nil {
		promptConfigMap["toc_enhance"] = *promptConfig.TocEnhance
	}
	if promptConfig.UseKG != nil {
		promptConfigMap["use_kg"] = *promptConfig.UseKG
	}
	if promptConfig.TavilyAPIKey != "" {
		promptConfigMap["tavily_api_key"] = promptConfig.TavilyAPIKey
	}
	if len(promptConfig.CrossLanguages) > 0 {
		promptConfigMap["cross_languages"] = promptConfig.CrossLanguages
	}
	if len(promptConfig.ReferenceMetadata) > 0 {
		promptConfigMap["reference_metadata"] = promptConfig.ReferenceMetadata
	}
	if len(promptConfig.Parameters) > 0 {
		params := make([]map[string]interface{}, len(promptConfig.Parameters))
		for i, p := range promptConfig.Parameters {
			params[i] = map[string]interface{}{
				"key":      p.Key,
				"optional": p.Optional,
			}
		}
		promptConfigMap["parameters"] = params
	}

	// Convert kbIDs to JSONSlice
	kbIDsJSON := make(entity.JSONSlice, len(kbIDs))
	for i, id := range kbIDs {
		kbIDsJSON[i] = id
	}

	if isCreate {
		// Generate UUID for new chat
		newID := uuid.New().String()
		newID = strings.ReplaceAll(newID, "-", "")
		if len(newID) > 32 {
			newID = newID[:32]
		}

		// Set default language
		language := "English"

		// Create new chat
		chat := &entity.Chat{
			ID:                     newID,
			TenantID:               tenantID,
			Name:                   &name,
			Description:            &description,
			Icon:                   &req.Icon,
			Language:               &language,
			LLMID:                  llmID,
			LLMSetting:             llmSetting,
			PromptConfig:           promptConfigMap,
			MetaDataFilter:         &metaDataFilter,
			TopN:                   topN,
			TopK:                   topK,
			RerankID:               rerankID,
			SimilarityThreshold:    similarityThreshold,
			VectorSimilarityWeight: vectorSimilarityWeight,
			KBIDs:                  kbIDsJSON,
			Status:                 strPtr("1"),
		}

		if err := s.chatDAO.Create(chat); err != nil {
			return nil, errors.New("Fail to new a chat")
		}

		// Get KB names
		kbNames, _ := s.getDatasetNamesAndIDs(chat.KBIDs)

		return &SetDialogResponse{
			Chat:    chat,
			KBNames: kbNames,
		}, nil
	}

	updateData := map[string]interface{}{
		"name":                     name,
		"description":              description,
		"icon":                     req.Icon,
		"llm_id":                   llmID,
		"llm_setting":              llmSetting,
		"prompt_config":            promptConfigMap,
		"meta_data_filter":         &metaDataFilter,
		"top_n":                    topN,
		"rerank_id":                rerankID,
		"similarity_threshold":     similarityThreshold,
		"vector_similarity_weight": vectorSimilarityWeight,
		"kb_ids":                   kbIDsJSON,
	}

	if writeTopK {
		updateData["top_k"] = topK
	}
	if err := s.chatDAO.UpdateByID(req.DialogID, tenantID, updateData); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrNoChatAuthorization
		}
		return nil, errors.New("Fail to update a chat")
	}

	// Get updated chat
	chat, err := s.getOwnedValidChat(userID, req.DialogID)
	if err != nil {
		return nil, errors.New("Fail to update a chat")
	}

	// Get KB names
	kbNames, _ := s.getDatasetNamesAndIDs(chat.KBIDs)

	return &SetDialogResponse{
		Chat:    chat,
		KBNames: kbNames,
	}, nil
}

// generateUniqueName generates a unique name by appending a number
func (s *ChatService) generateUniqueName(name string, existingNames []string) string {
	baseName := name
	counter := 1

	// Check if name already has a suffix like "(1)"
	if idx := strings.LastIndex(name, "("); idx > 0 {
		if idx2 := strings.LastIndex(name, ")"); idx2 > idx {
			if num, err := fmt.Sscanf(name[idx+1:idx2], "%d", &counter); err == nil && num == 1 {
				baseName = strings.TrimSpace(name[:idx])
				counter++
			}
		}
	}

	existingMap := make(map[string]bool)
	for _, n := range existingNames {
		existingMap[strings.ToLower(n)] = true
	}

	newName := name
	for {
		if !existingMap[strings.ToLower(newName)] {
			return newName
		}
		newName = fmt.Sprintf("%s(%d)", baseName, counter)
		counter++
	}
}

// splitModelNameAndFactory extracts the base model name (removes vendor suffix)
func (s *ChatService) splitModelNameAndFactory(embdID string) string {
	// Remove vendor suffix (e.g., "model@openai" -> "model")
	if idx := strings.LastIndex(embdID, "@"); idx > 0 {
		return embdID[:idx]
	}
	return embdID
}

// getEmbdIDs extracts embedding IDs from knowledge bases
func getEmbdIDs(kbs []*entity.Knowledgebase) []string {
	ids := make([]string, len(kbs))
	for i, kb := range kbs {
		ids[i] = kb.EmbdID
	}
	return ids
}

var ErrNoChatAuthorization = errors.New("no authorization")

func (s *ChatService) getOwnedValidChat(userID, chatID string) (*entity.Chat, error) {
	chat, err := s.chatDAO.GetByIDAndStatus(chatID, string(entity.StatusValid))
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrNoChatAuthorization
	}
	if err != nil {
		return nil, err
	}
	if userID == "" || chat.TenantID != userID {
		return nil, ErrNoChatAuthorization
	}
	return chat, nil
}

// DeleteChat only counts a transition from valid to invalid, even under a concurrent delete.
func (s *ChatService) DeleteChat(userID, chatID string) error {
	if _, err := s.getOwnedValidChat(userID, chatID); err != nil {
		return err
	}
	changed, err := s.chatDAO.SoftDeleteOwned(userID, chatID)
	if err != nil {
		return err
	}
	if !changed {
		return ErrNoChatAuthorization
	}
	return nil
}

// BulkDeleteChatsRequest matches DELETE /api/v1/chats request semantics.
type BulkDeleteChatsRequest struct {
	IDs       []string `json:"ids,omitempty"`
	DeleteAll bool     `json:"delete_all,omitempty"`
	ChatID    string   `json:"chat_id,omitempty"`
}

// checkDuplicateChatIDs
func checkDuplicateChatIDs(ids []string) ([]string, []string) {
	idCount := make(map[string]int, len(ids))
	uniqueIDs := make([]string, 0, len(ids))
	for _, id := range ids {
		id = strings.TrimSpace(id)
		if id == "" {
			continue
		}
		idCount[id]++
		if idCount[id] == 1 {
			uniqueIDs = append(uniqueIDs, id)
		}
	}

	duplicateMessages := make([]string, 0)
	for _, id := range uniqueIDs {
		if idCount[id] > 1 {
			duplicateMessages = append(duplicateMessages, fmt.Sprintf("Duplicate chat ids: %s", id))
		}
	}
	return uniqueIDs, duplicateMessages
}

// BulkDeleteChats commits each authorized deletion and reports only failed IDs for retries.
func (s *ChatService) BulkDeleteChats(userID string, req *BulkDeleteChatsRequest) (map[string]interface{}, error) {
	ids := req.IDs
	if req.DeleteAll {
		if ids != nil || req.ChatID != "" {
			return nil, errors.New("ambiguous selection")
		}
		chats, err := s.chatDAO.ListByTenantID(userID, string(entity.StatusValid))
		if err != nil {
			return nil, errors.New("Failed to list chats")
		}
		for _, chat := range chats {
			ids = append(ids, chat.ID)
		}
	}
	uniqueIDs, messages := checkDuplicateChatIDs(ids)
	if len(uniqueIDs) == 0 {
		return map[string]interface{}{}, nil
	}
	failedIDs := make([]string, 0)
	for _, id := range uniqueIDs {
		err := s.DeleteChat(userID, id)
		if err == nil {
			continue
		}
		failedIDs = append(failedIDs, id)
		if errors.Is(err, ErrNoChatAuthorization) {
			messages = append(messages, fmt.Sprintf("Chat(%s) not found.", id))
		} else {
			messages = append(messages, fmt.Sprintf("Failed to delete chat %s", id))
		}
	}
	count := len(uniqueIDs) - len(failedIDs)
	if count == 0 {
		return nil, errors.New(strings.Join(messages, "; "))
	}
	result := map[string]interface{}{"success_count": count}
	if len(messages) > 0 {
		result["errors"] = messages
		result["failed_ids"] = failedIDs
	}
	return result, nil
}

// strPtr returns a pointer to a string
func strPtr(s string) *string {
	return &s
}

// Helper to count UTF-8 characters (not bytes)
func (s *ChatService) countRunes(str string) int {
	return utf8.RuneCountInString(str)
}

// GetChatResponse get chat response with kb_names
// Reference: Python _build_chat_response
type GetChatResponse struct {
	*entity.Chat
	DatasetIDs []string `json:"dataset_ids"`
	KBNames    []string `json:"kb_names"`
}

// GetChat gets chat detail by ID with permission check
func (s *ChatService) GetChat(userID string, chatID string) (*GetChatResponse, error) {
	// Step 1: Get user tenants (same as Python UserTenantService.query(user_id=current_user.id))
	tenants, err := s.userTenantDAO.GetActiveByUserID(userID)
	if err != nil {
		return nil, fmt.Errorf("failed to get user tenants: %w", err)
	}

	// Step 2: Check if user has permission to access this chat
	// Python: for tenant in tenants: if DialogService.query(tenant_id=tenant.tenant_id, id=chat_id, status=StatusEnum.VALID.value): break
	hasPermission := false
	for _, tenant := range tenants {
		chats, err := s.chatDAO.QueryByTenantIDAndID(tenant.TenantID, chatID, "1")
		if err != nil {
			continue // Try next tenant
		}
		if len(chats) > 0 {
			hasPermission = true
			break
		}
	}

	if !hasPermission {
		return nil, fmt.Errorf("no authorization")
	}

	// Step 3: Get chat detail (same as Python DialogService.get_by_id(chat_id))
	chat, err := s.chatDAO.GetByID(chatID)
	if err != nil {
		return nil, fmt.Errorf("chat not found")
	}

	// Step 4: Build response with kb_names (same as Python _build_chat_response)
	// Resolve kb_ids to kb_names
	kbNames, datasetIDs := s.getDatasetNamesAndIDs(chat.KBIDs)

	return &GetChatResponse{
		Chat:       chat,
		DatasetIDs: datasetIDs,
		KBNames:    kbNames,
	}, nil
}
