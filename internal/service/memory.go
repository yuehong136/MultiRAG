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
	"crypto/sha256"
	"errors"
	"fmt"
	"multirag/internal/common"
	"reflect"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"multirag/internal/dao"
	"multirag/internal/engine"
	enginetypes "multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/utility"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

const (
	// MemoryNameLimit is the maximum length allowed for memory names
	MemoryNameLimit = 128
	// MemorySizeLimit is the maximum memory size in bytes (5MB)
	MemorySizeLimit = 5242880
)

// Note: MemoryType, MemoryTypeRaw, MemoryTypeSemantic, MemoryTypeEpisodic,
// MemoryTypeProcedural, and CalculateMemoryType are defined in the dao package
// and imported as dao.MemoryType, dao.MemoryTypeRaw, etc.

// TenantPermission defines the access permission levels for memory resources
// Note: This type is specific to the service layer
type TenantPermission string

const (
	// TenantPermissionMe restricts access to the owner only
	TenantPermissionMe TenantPermission = "me"
	// TenantPermissionTeam allows access within the same team
	TenantPermissionTeam TenantPermission = "team"
	// TenantPermissionAll allows access to all tenants
	TenantPermissionAll TenantPermission = "all"
)

// validPermissions defines which permission values are valid
var validPermissions = map[TenantPermission]bool{
	TenantPermissionMe:   true,
	TenantPermissionTeam: true,
	TenantPermissionAll:  true,
}

// ForgettingPolicy defines the strategy for forgetting old memory entries
type ForgettingPolicy string

const (
	// ForgettingPolicyFIFO uses First-In-First-Out strategy for forgetting
	ForgettingPolicyFIFO ForgettingPolicy = "FIFO"
)

// validForgettingPolicies defines which forgetting policies are valid
var ErrMemoryAccessDenied = errors.New("no authorization to update memory")

var errMemoryModelUnavailable = errors.New("memory models must be active chat and embedding models owned by the tenant")

var validForgettingPolicies = map[ForgettingPolicy]bool{
	ForgettingPolicyFIFO: true,
}

//
// Note: CalculateMemoryType and GetMemoryTypeHuman functions have been moved to dao package
// Use dao.CalculateMemoryType() and dao.GetMemoryTypeHuman() instead

// PromptAssembler handles the assembly of system prompts for memory extraction
type PromptAssembler struct{}

// SYSTEM_BASE_TEMPLATE is the base template for the system prompt used in memory extraction
// It includes placeholders for type-specific instructions, timestamp format, and max items
var SYSTEM_BASE_TEMPLATE = `**Memory Extraction Specialist**
You are an expert at analyzing conversations to extract structured memory.

{type_specific_instructions}


**OUTPUT REQUIREMENTS:**
1. Output MUST be valid JSON
2. Follow the specified output format exactly
3. Each extracted item MUST have: content, valid_at, invalid_at
4. Timestamps in {timestamp_format} format
5. Only extract memory types specified above
6. Maximum {max_items} items per type
`

// TYPE_INSTRUCTIONS contains specific instructions for each memory type extraction
var TYPE_INSTRUCTIONS = map[string]string{
	"semantic": `
**EXTRACT SEMANTIC KNOWLEDGE:**
- Universal facts, definitions, concepts, relationships
- Time-invariant, generally true information

**Timestamp Rules:**
- valid_at: When the fact became true
- invalid_at: When it becomes false or empty if still true
`,
	"episodic": `
**EXTRACT EPISODIC KNOWLEDGE:**
- Specific experiences, events, personal stories
- Time-bound, person-specific, contextual

**Timestamp Rules:**
- valid_at: Event start/occurrence time
- invalid_at: Event end time or empty if instantaneous
`,
	"procedural": `
**EXTRACT PROCEDURAL KNOWLEDGE:**
- Processes, methods, step-by-step instructions
- Goal-oriented, actionable, often includes conditions

**Timestamp Rules:**
- valid_at: When procedure becomes valid/effective
- invalid_at: When it expires/becomes obsolete or empty if current
`,
}

// OUTPUT_TEMPLATES defines the output format for each memory type
var OUTPUT_TEMPLATES = map[string]string{
	"semantic":   `"semantic": [{"content": "Clear factual statement", "valid_at": "timestamp or empty", "invalid_at": "timestamp or empty"}]`,
	"episodic":   `"episodic": [{"content": "Narrative event description", "valid_at": "event start timestamp", "invalid_at": "event end timestamp or empty"}]`,
	"procedural": `"procedural": [{"content": "Actionable instructions", "valid_at": "procedure effective timestamp", "invalid_at": "procedure expiration timestamp or empty"}]`,
}

// AssembleSystemPrompt generates a complete system prompt for memory extraction
//
// Parameters:
//   - memoryTypes: Array of memory type names to extract (e.g., ["semantic", "episodic"])
//
// Returns:
//   - string: Complete system prompt with type-specific instructions and output format
func (PromptAssembler) AssembleSystemPrompt(memoryTypes []string) string {
	typesToExtract := getTypesToExtract(memoryTypes)
	if len(typesToExtract) == 0 {
		typesToExtract = []string{"raw"}
	}

	typeInstructions := generateTypeInstructions(typesToExtract)
	outputFormat := generateOutputFormat(typesToExtract)

	fullPrompt := strings.Replace(SYSTEM_BASE_TEMPLATE, "{type_specific_instructions}", typeInstructions, 1)
	fullPrompt = strings.Replace(fullPrompt, "{timestamp_format}", "ISO 8601", 1)
	fullPrompt = strings.Replace(fullPrompt, "{max_items}", "5", 1)

	fullPrompt += fmt.Sprintf("\n**REQUIRED OUTPUT FORMAT (JSON):\n```json\n{\n%s\n}\n```\n", outputFormat)

	return fullPrompt
}

// getTypesToExtract filters out "raw" type and returns valid memory types
func getTypesToExtract(requestedTypes []string) []string {
	types := make(map[string]bool)
	for _, rt := range requestedTypes {
		lowerRT := strings.ToLower(rt)
		if lowerRT != "raw" {
			if _, ok := dao.MemoryTypeMap[lowerRT]; ok {
				types[lowerRT] = true
			}
		}
	}
	result := make([]string, 0, len(types))
	for t := range types {
		result = append(result, t)
	}
	return result
}

// generateTypeInstructions concatenates type-specific instructions
func generateTypeInstructions(typesToExtract []string) string {
	var instructions []string
	for _, mt := range typesToExtract {
		if instr, ok := TYPE_INSTRUCTIONS[mt]; ok {
			instructions = append(instructions, instr)
		}
	}
	return strings.Join(instructions, "\n")
}

// generateOutputFormat concatenates output format templates
func generateOutputFormat(typesToExtract []string) string {
	var outputParts []string
	for _, mt := range typesToExtract {
		if tmpl, ok := OUTPUT_TEMPLATES[mt]; ok {
			outputParts = append(outputParts, tmpl)
		}
	}
	return strings.Join(outputParts, ",\n")
}

// MemoryService handles business logic for memory operations
// It provides methods for creating, updating, deleting, and querying memories
type MemoryService struct {
	queue        memoryQueue
	memoryDAO    *dao.MemoryDAO
	messageStore enginetypes.MemoryMessageStore
	docEngine    engine.DocEngine
}

// NewMemoryService creates a new MemoryService instance
//
// Returns:
//   - *MemoryService: Initialized service instance with DAO
func NewMemoryService(stores ...enginetypes.MemoryMessageStore) *MemoryService {
	store, _ := engine.Get().(enginetypes.MemoryMessageStore)
	if len(stores) > 0 {
		store = stores[0]
	}
	docEngine, _ := store.(engine.DocEngine)
	return &MemoryService{
		docEngine:    docEngine,
		memoryDAO:    dao.NewMemoryDAO(),
		messageStore: store,
	}
}

// CreateMemoryRequest defines the request structure for creating a memory
type CreateMemoryRequest struct {
	// Name is the memory name (required, max 128 characters)
	Name string `json:"name" binding:"required"`
	// MemoryType is the array of memory type names (required)
	MemoryType []string `json:"memory_type" binding:"required"`
	// EmbdID is the embedding model ID (required)
	EmbdID string `json:"embd_id" binding:"required"`
	// LLMID is the language model ID (required)
	LLMID string `json:"llm_id" binding:"required"`
	// TenantEmbdID is the tenant-specific embedding model ID (optional)
	TenantEmbdID *string `json:"tenant_embd_id"`
	// TenantLLMID is the tenant-specific language model ID (optional)
	TenantLLMID *string `json:"tenant_llm_id"`
}

// UpdateMemoryRequest defines the request structure for updating a memory
// All fields are optional, only provided fields will be updated
type UpdateMemoryRequest struct {
	// Name is the new memory name (optional)
	Name *string `json:"name"`
	// Permissions is the new permission level (optional)
	Permissions *string `json:"permissions"`
	// LLMID is the new language model ID (optional)
	LLMID *string `json:"llm_id"`
	// EmbdID is the new embedding model ID (optional)
	EmbdID *string `json:"embd_id"`
	// TenantLLMID is the new tenant-specific language model ID (optional)
	TenantLLMID *string `json:"tenant_llm_id"`
	// TenantEmbdID is the new tenant-specific embedding model ID (optional)
	TenantEmbdID *string `json:"tenant_embd_id"`
	// MemoryType is the new array of memory type names (optional)
	MemoryType []string `json:"memory_type"`
	// MemorySize is the new memory size in bytes (optional, max 5MB)
	MemorySize *int64 `json:"memory_size"`
	// ForgettingPolicy is the new forgetting policy (optional)
	ForgettingPolicy *string `json:"forgetting_policy"`
	// Temperature is the new temperature value (optional, range [0, 1])
	Temperature *float64 `json:"temperature"`
	// Avatar is the new avatar URL (optional)
	Avatar *string `json:"avatar"`
	// Description is the new description (optional)
	Description *string `json:"description"`
	// SystemPrompt is the new system prompt (optional)
	SystemPrompt *string `json:"system_prompt"`
	// UserPrompt is the new user prompt (optional)
	UserPrompt *string `json:"user_prompt"`
}

// CreateMemoryResponse defines the response structure for memory operations
// Uses struct embedding to extend Memory struct with API-specific fields
type CreateMemoryResponse struct {
	entity.Memory
	OwnerName  *string  `json:"owner_name,omitempty"`
	MemoryType []string `json:"memory_type"`
}

// ListMemoryResponse defines the response structure for listing memories
type ListMemoryResponse struct {
	// MemoryList is the array of memory objects
	MemoryList []map[string]interface{} `json:"memory_list"`
	// TotalCount is the total number of memories
	TotalCount int64 `json:"total_count"`
}

func validateMemoryName(name string) error {
	if err := common.ValidateName(name); err != nil {
		return err
	}
	if utf8.RuneCountInString(name) > MemoryNameLimit {
		return fmt.Errorf("memory name exceeds limit of %d characters", MemoryNameLimit)
	}
	return nil
}

// uniqueName applies the storage limit to both the input and its final suffix.
func (s *MemoryService) uniqueName(ctx context.Context, db *gorm.DB, name, tenantID, exceptID string) (string, error) {
	name = strings.TrimSpace(name)
	if err := validateMemoryName(name); err != nil {
		return "", err
	}
	var lookupErr error
	unique, err := common.DuplicateName(func(candidate, owner string) bool {
		rows, err := s.memoryDAO.GetByNameAndTenant(ctx, db, candidate, owner)
		if err != nil {
			lookupErr = err
			return false
		}
		for _, row := range rows {
			if row.ID != exceptID {
				return true
			}
		}
		return false
	}, name, tenantID)
	if lookupErr != nil {
		return "", fmt.Errorf("failed to check memory name: %w", lookupErr)
	}
	if err != nil {
		return "", err
	}
	if unique != name {
		if err := validateMemoryName(unique); err != nil {
			return "", err
		}
	}
	return unique, nil
}

// CreateMemory creates a new memory with the given parameters
// It validates the request, generates a unique name if needed, and creates the memory record
//
// Parameters:
//   - tenantID: The tenant ID for which to create the memory
//   - req: The memory creation request containing name, memory_type, embd_id, llm_id, etc.
//
// Returns:
//   - *CreateMemoryResponse: The created memory details
//   - error: Error if validation fails or creation fails
func (s *MemoryService) CreateMemory(ctx context.Context, tenantID string, req *CreateMemoryRequest) (*CreateMemoryResponse, error) {
	if req == nil {
		return nil, errors.New("memory creation request is required")
	}
	if tenantID == "" || tenantID != strings.TrimSpace(tenantID) {
		return nil, errMemoryModelUnavailable
	}
	if dao.DB == nil {
		return nil, errors.New("memory model storage is unavailable")
	}

	memoryName, err := s.uniqueName(ctx, dao.DB, req.Name, tenantID, "")
	if err != nil {
		return nil, err
	}

	if !isList(req.MemoryType) {
		return nil, errors.New("memory type must be a list")
	}

	memoryTypeSet := make(map[string]bool)
	for _, mt := range req.MemoryType {
		lowerMT := strings.ToLower(mt)
		if _, ok := dao.MemoryTypeMap[lowerMT]; !ok {
			return nil, fmt.Errorf("memory type '%s' is not supported", mt)
		}
		memoryTypeSet[lowerMT] = true
	}
	uniqueMemoryTypes := make([]string, 0, len(memoryTypeSet))
	for mt := range memoryTypeSet {
		uniqueMemoryTypes = append(uniqueMemoryTypes, mt)
	}

	memoryTypeInt := dao.CalculateMemoryType(uniqueMemoryTypes)
	systemPrompt := PromptAssembler{}.AssembleSystemPrompt(uniqueMemoryTypes)

	newID := utility.GenerateUUID()

	memory := &entity.Memory{
		ID:               newID,
		Name:             memoryName,
		TenantID:         tenantID,
		MemoryType:       memoryTypeInt,
		StorageType:      "table",
		EmbdID:           req.EmbdID,
		LLMID:            req.LLMID,
		Permissions:      "me",
		MemorySize:       MemorySizeLimit,
		ForgettingPolicy: string(ForgettingPolicyFIFO),
		Temperature:      0.5,
		SystemPrompt:     &systemPrompt,
	}

	// Keep each binding active and owned until the memory INSERT commits. The
	// generic selector helper uses zero for unresolved models; zero is never a
	// usable binding for this consumer.
	var createdMemory *entity.Memory
	if err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		llmID, err := memoryTenantModelID(tx, tenantID, req.LLMID, req.TenantLLMID, entity.ModelTypeChat)
		if err != nil {
			return err
		}
		embdID, err := memoryTenantModelID(tx, tenantID, req.EmbdID, req.TenantEmbdID, entity.ModelTypeEmbedding)
		if err != nil {
			return err
		}
		memory.TenantLLMID = &llmID
		if embdID != "" {
			memory.TenantEmbdID = &embdID
		}
		if err := s.memoryDAO.Create(ctx, tx, memory); err != nil {
			return err
		}
		createdMemory, err = s.memoryDAO.GetByID(ctx, tx, newID)
		return err
	}); err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if errors.Is(err, errMemoryModelUnavailable) {
			return nil, errMemoryModelUnavailable
		}
		return nil, errors.New("could not create new memory")
	}

	return formatRetDataFromMemory(createdMemory), nil
}

// memoryTenantModelID resolves registered models within the tenant before
// checking the separate legacy inventory. Only an authorized shared TEI
// default has no tenant model row. A missing explicit ID always fails.
func memoryTenantModelID(tx *gorm.DB, tenantID, selector string, explicitID *string, modelType entity.ModelType) (string, error) {
	if selector == "" || selector != strings.TrimSpace(selector) || len(selector) > 128 {
		return "", errMemoryModelUnavailable
	}
	if modelType == entity.ModelTypeEmbedding && explicitID == nil {
		if name, builtin := builtinEmbeddingName(selector); builtin {
			if _, _, err := configuredBuiltinEmbedding(name, "default", modelType); err != nil {
				return "", errMemoryModelUnavailable
			}
			row, err := tenantBuiltinEmbedding(tx.Clauses(clause.Locking{Strength: "SHARE"}), tenantID, name)
			if errors.Is(err, gorm.ErrRecordNotFound) || errors.Is(err, errModelDisabled) {
				return "", errMemoryModelUnavailable
			}
			if err != nil || row == nil {
				return "", err
			}
			if row.ID <= 0 {
				return "", errMemoryModelUnavailable
			}
			return strconv.FormatInt(row.ID, 10), nil
		}
	}
	id, registered := RegisteredSelector(selector)
	if !registered && explicitID == nil && strings.Contains(selector, "@") {
		name, instance, provider, err := splitModelInstance(selector)
		if err != nil {
			return "", errMemoryModelUnavailable
		}
		// Resolve the same provider and instance as inference. A disabled or
		// mistyped registration must never fall through to a numeric namesake.
		owners := dao.TenantProviderByName(tx.Model(&entity.TenantModelProvider{}), tenantID, provider).Select("id")
		var row entity.TenantModel
		err = tx.Model(&entity.TenantModel{}).Select("tenant_model.id").
			Joins("JOIN tenant_model_instance i ON i.id = tenant_model.instance_id AND i.provider_id = tenant_model.provider_id").
			Where("tenant_model.provider_id IN (?) AND i.instance_name = ? AND tenant_model.model_name = ?", owners, instance, name).
			Clauses(clause.Locking{Strength: "SHARE"}).Take(&row).Error
		if err == nil {
			if !models.IsRegisteredModelID(row.ID) {
				return "", errMemoryModelUnavailable
			}
			id, registered = row.ID, true
		} else if !errors.Is(err, gorm.ErrRecordNotFound) {
			return "", err
		} else if strings.Count(selector, "@") > 1 {
			return "", errMemoryModelUnavailable
		}
	}
	if explicitID != nil && models.IsRegisteredModelID(*explicitID) {
		if registered && id != *explicitID {
			return "", errMemoryModelUnavailable
		}
		id = *explicitID
		registered = true
	}
	if registered {
		if explicitID != nil && id != *explicitID {
			return "", errMemoryModelUnavailable
		}
		model, instance, provider, err := getModelInstanceAndProviderByID(tx.Clauses(clause.Locking{Strength: "SHARE"}), tenantID, id, modelType)
		if err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return "", errMemoryModelUnavailable
			}
			return "", err
		}
		switch selector {
		case id, "model:" + id, model.ModelName, model.ModelName + "@" + provider.ProviderName, model.ModelName + "@" + instance.InstanceName + "@" + provider.ProviderName:
			return id, nil
		default:
			return "", errMemoryModelUnavailable
		}
	}
	query := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("tenant_id = ? AND status = ? AND mdl_type = ? AND id > 0", tenantID, "1", modelType.String())
	selectorID, numericSelector := int64(0), true
	for i, character := range selector {
		if i == 0 && (character == '+' || character == '-') {
			continue
		}
		if character < '0' || character > '9' {
			numericSelector = false
			break
		}
	}
	if numericSelector {
		var err error
		selectorID, err = strconv.ParseInt(selector, 10, 64)
		if err != nil || selectorID <= 0 {
			return "", errMemoryModelUnavailable
		}
	}
	if explicitID != nil {
		if *explicitID == "" || *explicitID != strings.TrimSpace(*explicitID) {
			return "", errMemoryModelUnavailable
		}
		id, err := strconv.ParseInt(*explicitID, 10, 64)
		if err != nil || id <= 0 || numericSelector && selectorID != id {
			return "", errMemoryModelUnavailable
		}
		query = query.Where("id = ?", id)
	} else if numericSelector {
		query = query.Where("id = ?", selectorID)
	}
	if !numericSelector {
		name, factory := NewTenantLLMService().SplitModelNameAndFactory(selector)
		if name == "" {
			return "", errMemoryModelUnavailable
		}
		query = query.Where("llm_name = ?", name)
		if factory != "" {
			query = query.Where("llm_factory = ?", factory)
		}
	}
	var rows []entity.TenantLLM
	if err := query.Order("id").Limit(2).Find(&rows).Error; err != nil {
		return "", err
	}
	if len(rows) != 1 || rows[0].ID <= 0 || rows[0].LLMName == nil || strings.TrimSpace(*rows[0].LLMName) == "" {
		return "", errMemoryModelUnavailable
	}
	return fmt.Sprint(rows[0].ID), nil
}

// UpdateMemory updates an existing memory with the provided fields
// Only the fields specified in the request will be updated (partial update)
//
// Parameters:
//   - userID: The acting user, which may differ from the owner of a shared memory
//   - memoryID: The ID of the memory to update
//   - req: The update request with optional fields to update
//
// Returns:
//   - *CreateMemoryResponse: The updated memory details
//   - error: Error if validation fails or update fails
func (s *MemoryService) UpdateMemory(ctx context.Context, userID string, memoryID string, req *UpdateMemoryRequest) (*CreateMemoryResponse, error) {
	if dao.DB == nil {
		return nil, errors.New("memory SQL unavailable")
	}
	currentMemory, err := accessibleMemoryForUpdate(dao.DB.WithContext(ctx), userID, memoryID)
	if err != nil {
		return nil, err
	}
	ownerID := currentMemory.TenantID
	if req == nil {
		return nil, errors.New("memory update is required")
	}
	updateDict := make(map[string]interface{})

	if req.Permissions != nil {
		perm := TenantPermission(strings.ToLower(strings.TrimSpace(*req.Permissions)))
		if userID != ownerID && string(perm) != currentMemory.Permissions {
			return nil, ErrMemoryAccessDenied
		}
		if !validPermissions[perm] {
			return nil, fmt.Errorf("unknown permission '%s'", *req.Permissions)
		}
		updateDict["permissions"] = string(perm)
	}

	if req.Name != nil {
		memoryName := strings.TrimSpace(*req.Name)
		if memoryName != strings.TrimSpace(currentMemory.Name) || memoryName == "" {
			memoryName, err = s.uniqueName(ctx, dao.DB, memoryName, ownerID, memoryID)
			if err != nil {
				return nil, err
			}
			updateDict["name"] = memoryName
		}
	}

	if req.LLMID != nil {
		updateDict["llm_id"] = strings.TrimSpace(*req.LLMID)
	}

	if req.EmbdID != nil {
		updateDict["embd_id"] = strings.TrimSpace(*req.EmbdID)
	}

	for key, ref := range map[string]*string{"tenant_llm_id": req.TenantLLMID, "tenant_embd_id": req.TenantEmbdID} {
		if ref == nil {
			continue
		}
		id := strings.TrimSpace(*ref)
		if id != "0" && !validModelReference(id) {
			return nil, fmt.Errorf("invalid %s", key)
		}
		updateDict[key] = id
	}
	if req.MemoryType != nil {
		if len(req.MemoryType) == 0 {
			return nil, errors.New("memory type must not be empty")
		}
		memoryTypeSet := make(map[string]bool)
		for _, mt := range req.MemoryType {
			lowerMT := strings.ToLower(strings.TrimSpace(mt))
			if _, ok := dao.MemoryTypeMap[lowerMT]; !ok {
				return nil, fmt.Errorf("memory type '%s' is not supported", mt)
			}
			memoryTypeSet[lowerMT] = true
		}
		uniqueMemoryTypes := make([]string, 0, len(memoryTypeSet))
		for mt := range memoryTypeSet {
			uniqueMemoryTypes = append(uniqueMemoryTypes, mt)
		}
		updateDict["memory_type"] = uniqueMemoryTypes
	}

	if req.MemorySize != nil {
		memorySize := *req.MemorySize
		if !(memorySize > 0 && memorySize <= MemorySizeLimit) {
			return nil, fmt.Errorf("memory size should be in range (0, %d] Bytes", MemorySizeLimit)
		}
		updateDict["memory_size"] = memorySize
	}

	if req.ForgettingPolicy != nil {
		fp := ForgettingPolicy(strings.ToUpper(strings.TrimSpace(*req.ForgettingPolicy)))
		if !validForgettingPolicies[fp] {
			return nil, fmt.Errorf("forgetting policy '%s' is not supported", *req.ForgettingPolicy)
		}
		updateDict["forgetting_policy"] = string(fp)
	}

	if req.Temperature != nil {
		temp := *req.Temperature
		if !(temp >= 0 && temp <= 1) {
			return nil, errors.New("temperature should be in range [0, 1]")
		}
		updateDict["temperature"] = temp
	}

	for _, field := range []string{"avatar", "description", "system_prompt", "user_prompt"} {
		switch field {
		case "avatar":
			if req.Avatar != nil {
				updateDict["avatar"] = *req.Avatar
			}
		case "description":
			if req.Description != nil {
				updateDict["description"] = *req.Description
			}
		case "system_prompt":
			if req.SystemPrompt != nil {
				updateDict["system_prompt"] = *req.SystemPrompt
			}
		case "user_prompt":
			if req.UserPrompt != nil {
				updateDict["user_prompt"] = *req.UserPrompt
			}
		}
	}

	updateDict = memoryUpdateDiff(currentMemory, updateDict)

	if len(updateDict) == 0 {
		return formatRetDataFromMemory(currentMemory), nil
	}

	notAllowedUpdate := []string{}
	for _, f := range []string{"tenant_embd_id", "embd_id", "memory_type"} {
		if _, ok := updateDict[f]; ok {
			notAllowedUpdate = append(notAllowedUpdate, f)
		}
	}
	// Appends hold a shared memory lock through their external writes. Do not
	// let a message arrive between the emptiness check and the SQL mutation.
	var saved entity.Memory
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var locked entity.Memory
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND tenant_id=?", memoryID, ownerID).Take(&locked).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return ErrMemoryAccessDenied
			}
			return err
		}
		// A revoked membership or a transition to managed storage may not
		// change the memory row itself while this writer waits for its lock.
		if _, err := accessibleMemoryForUpdate(tx, userID, memoryID); err != nil {
			return err
		}
		if !reflect.DeepEqual(&locked, currentMemory) {
			return errors.New("memory changed during update, retry")
		}
		if len(notAllowedUpdate) > 0 {
			messages, err := s.listMemoryMessages(ctx, currentMemory, nil, "", 1, 1, true)
			if err != nil {
				return fmt.Errorf("failed to check memory messages: %w", err)
			}
			if total, ok := messages["total_count"].(int64); !ok || total != 0 {
				return fmt.Errorf("can't update %v when memory isn't empty", notAllowedUpdate)
			}
		}

		for _, model := range []struct {
			key               string
			kind              entity.ModelType
			selector, binding *string
		}{
			{"llm_id", entity.ModelTypeChat, req.LLMID, req.TenantLLMID},
			{"embd_id", entity.ModelTypeEmbedding, req.EmbdID, req.TenantEmbdID},
		} {
			key := "tenant_" + model.key
			id, bindingChanged := updateDict[key].(string)
			_, selectorChanged := updateDict[model.key]
			if !bindingChanged && !selectorChanged {
				continue
			}
			if userID != ownerID && !selectorChanged {
				return ErrMemoryAccessDenied
			}
			// The owner may explicitly clear a legacy binding without replacing
			// the model. Never use zero as a resolved model for a new selector.
			if !selectorChanged && id == "0" {
				continue
			}
			// A matching field may have been removed from the diff. Validate the
			// pair as supplied, including an unchanged explicit binding.
			selector := id
			if model.selector != nil {
				selector = strings.TrimSpace(*model.selector)
			}
			var explicit *string
			if model.binding != nil {
				value := strings.TrimSpace(*model.binding)
				explicit = &value
			}
			resolved, err := memoryTenantModelID(tx, ownerID, selector, explicit, model.kind)
			if err != nil {
				if userID != ownerID && errors.Is(err, errMemoryModelUnavailable) {
					return ErrMemoryAccessDenied
				}
				return err
			}
			if resolved == "" {
				updateDict[key] = nil
			} else {
				updateDict[key] = resolved
			}
		}
		if _, ok := updateDict["memory_type"]; ok {
			if _, ok := updateDict["system_prompt"]; !ok {
				memoryTypes := dao.GetMemoryTypeHuman(currentMemory.MemoryType)
				if len(memoryTypes) > 0 && currentMemory.SystemPrompt != nil {
					defaultPrompt := PromptAssembler{}.AssembleSystemPrompt(memoryTypes)
					if *currentMemory.SystemPrompt == defaultPrompt {
						if types, ok := updateDict["memory_type"].([]string); ok {
							updateDict["system_prompt"] = PromptAssembler{}.AssembleSystemPrompt(types)
						}
					}
				}
			}
		}

		if err := s.memoryDAO.UpdateByID(ctx, tx.Where("tenant_id = ?", ownerID), memoryID, updateDict); err != nil {
			return err
		}
		return tx.Where("id = ? AND tenant_id = ?", memoryID, ownerID).Take(&saved).Error
	})
	if err != nil {
		return nil, err
	}
	return formatRetDataFromMemory(&saved), nil
}

// DeleteMemory removes an owned legacy SQL memory. Managed memories and
// writer-fenced records require the Python revision lifecycle.
func (s *MemoryService) DeleteMemory(ctx context.Context, userID, memoryID string) error {
	if dao.DB == nil {
		return errors.New("memory SQL unavailable")
	}
	if _, _, err := enginetypes.MemoryMessageAddress(userID, memoryID, 0); err != nil {
		return ErrMemoryUnavailable
	}
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		legacy, err := scopedLegacyMemoryQuery(tx, true)
		if err != nil {
			return err
		}
		var memory entity.Memory
		if err := legacy.Clauses(clause.Locking{Strength: "UPDATE"}).Where("m.id=? AND m.tenant_id=?", memoryID, userID).Take(&memory).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return ErrMemoryUnavailable
			}
			return err
		}
		if err := AuthorizeLinkTenant(tx, userID, userID); err != nil {
			if errors.Is(err, ErrLinkUnavailable) {
				return ErrMemoryUnavailable
			}
			return err
		}
		result := tx.Where("id=? AND tenant_id=?", memoryID, userID).Delete(&entity.Memory{})
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != 1 {
			return ErrMemoryUnavailable
		}
		return nil
	})
}

// Only the model owner may resolve private instance names. Shared readers
// continue to see the reference stored on the memory.
func memoryModelIDs(memories []*entity.MemoryListItem, userID string) []string {
	ids := make([]string, 0, len(memories)*2)
	for _, m := range memories {
		if m.TenantID != userID {
			continue
		}
		for _, binding := range []*string{m.TenantLLMID, m.TenantEmbdID} {
			if binding != nil {
				if id, ok := RegisteredSelector(strings.TrimSpace(*binding)); ok {
					ids = append(ids, id)
				}
			}
		}
	}
	return ids
}

func resolveTenantModelDisplayName(binding *string, raw string, capability entity.ModelType, labels map[string]dao.MemoryModelLabel) string {
	fallback := strings.TrimSpace(raw)
	if binding == nil {
		return fallback
	}
	id, ok := RegisteredSelector(strings.TrimSpace(*binding))
	if !ok {
		return fallback
	}
	m, found := labels[id]
	if !found || m.ModelType&int(capability) == 0 {
		return fallback
	}
	model, instance, provider := strings.TrimSpace(m.ModelName), strings.TrimSpace(m.InstanceName), strings.TrimSpace(m.ProviderName)
	if model == "" || instance == "" || provider == "" {
		return fallback
	}
	return model + "@" + instance + "@" + provider
}

// ListMemories restricts tenant filters to active, accessible legacy memories.
func (s *MemoryService) ListMemories(ctx context.Context, userID string, tenantIDs []string, memoryTypes []string, storageType string, keywords string, page int, pageSize int) (*ListMemoryResponse, error) {
	scope, err := accessibleMemoryQuery(ctx, userID)
	if err != nil {
		return nil, err
	}
	memories, total, err := s.memoryDAO.GetByFilter(ctx, scope, tenantIDs, memoryTypes, storageType, keywords, page, pageSize)
	if err != nil {
		return nil, err
	}

	labels, err := s.memoryDAO.ModelLabels(ctx, dao.DB, userID, memoryModelIDs(memories, userID))
	if err != nil {
		return nil, err
	}
	memoryList := make([]map[string]interface{}, 0, len(memories))
	for _, m := range memories {
		resp := formatRetDataFromMemoryListItem(m)
		var createDateStr *string
		if resp.CreateTime != nil {
			createDateStr = formatDateToString(*resp.CreateTime)
		}
		visible := labels
		if m.TenantID != userID {
			visible = nil
		}
		memoryMap := map[string]interface{}{
			"llm_id":          resolveTenantModelDisplayName(m.TenantLLMID, m.LLMID, entity.ModelTypeChat, visible),
			"embd_id":         resolveTenantModelDisplayName(m.TenantEmbdID, m.EmbdID, entity.ModelTypeEmbedding, visible),
			"embedding_space": fmt.Sprintf("%x", sha256.Sum256([]byte(memorySearchEmbeddingKey(&m.Memory)))),
			"id":              resp.ID,
			"name":            resp.Name,
			"avatar":          resp.Avatar,
			"tenant_id":       resp.TenantID,
			"owner_name":      resp.OwnerName,
			"memory_type":     resp.MemoryType,
			"storage_type":    resp.StorageType,
			"permissions":     resp.Permissions,
			"description":     resp.Description,
			"create_time":     resp.CreateTime,
			"create_date":     createDateStr,
		}
		memoryList = append(memoryList, memoryMap)
	}

	return &ListMemoryResponse{
		MemoryList: memoryList,
		TotalCount: total,
	}, nil
}

// GetMemoryConfig reads only a legacy memory visible to the authenticated
// caller, using the same access scope as list and message requests.
func (s *MemoryService) GetMemoryConfig(ctx context.Context, userID, memoryID string) (*CreateMemoryResponse, error) {
	scope, err := accessibleMemoryQuery(ctx, userID)
	if err != nil {
		return nil, err
	}
	memory, err := s.memoryDAO.GetWithOwnerNameByID(ctx, scope, memoryID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrMemoryUnavailable
	}
	if err != nil {
		return nil, err
	}
	return formatRetDataFromMemoryListItem(memory), nil
}

// isList checks if a value is a list or array type
// This is a utility function for type validation
//
// Example:
//
//	isList([]string{"a", "b"}) returns true
//	isList("test") returns false
func isList(v interface{}) bool {
	switch v.(type) {
	case []interface{}, []string:
		return true
	default:
		return false
	}
}

// formatRetDataFromMemory converts a Memory model to CreateMemoryResponse format
// This is a utility function for formatting memory data for API responses
func formatRetDataFromMemory(memory *entity.Memory) *CreateMemoryResponse {
	memoryTypes := dao.GetMemoryTypeHuman(memory.MemoryType)

	resp := &CreateMemoryResponse{
		Memory:     *memory,
		OwnerName:  nil,
		MemoryType: memoryTypes,
	}
	return resp
}

func formatDateToString(t int64) *string {
	if t == 0 {
		return nil
	}
	// Database stores timestamps in milliseconds, convert to seconds
	if t > 1e10 {
		t = t / 1000
	}
	timeObj := time.Unix(t, 0)
	s := timeObj.Format("2006-01-02 15:04:05")
	return &s
}

// formatRetDataFromMemoryListItem converts a MemoryListItem to CreateMemoryResponse
// This function is used for both list and detail memory responses where owner_name is from JOIN query
func formatRetDataFromMemoryListItem(memory *entity.MemoryListItem) *CreateMemoryResponse {
	memoryTypes := dao.GetMemoryTypeHuman(memory.MemoryType)
	resp := &CreateMemoryResponse{
		Memory:     memory.Memory,
		OwnerName:  memory.OwnerName,
		MemoryType: memoryTypes,
	}
	return resp
}

// AddMessage filters inaccessible memories and queues the raw message for
// memory extraction. The currentUserID is used only for access control; msg.UserID
// is the attribution stored on the message and may differ for API-token callers.
func (s *MemoryService) AddMessage(ctx context.Context, currentUserID string, memoryIDs []string, msg MemoryMessage) (bool, string, error) {
	requestedMemoryIDs := splitFilterValues(memoryIDs)
	if len(requestedMemoryIDs) == 0 {
		return false, "Memory not found.", nil
	}
	for _, id := range memoryIDs {
		if strings.TrimSpace(id) == "" {
			return false, "Memory not found.", nil
		}
	}
	memories, err := s.filterAccessibleMemories(ctx, currentUserID, memoryIDs)
	if err != nil {
		return false, "Memory storage unavailable.", err
	}
	if len(memories) == 0 {
		return false, "Memory not found.", nil
	}

	accessibleMemoryIDs := make([]string, 0, len(memories))
	for _, memory := range memories {
		if memory != nil {
			accessibleMemoryIDs = append(accessibleMemoryIDs, memory.ID)
		}
	}
	missingMemoryIDs := missingRequestedMemoryIDs(requestedMemoryIDs, accessibleMemoryIDs)

	// Authorize the entire set before any embedding, counter allocation or write.
	if len(missingMemoryIDs) > 0 {
		return false, "Memory not found.", nil
	}
	res, err := NewMemoryMessageService(s).QueueSaveToMemoryTask(ctx, accessibleMemoryIDs, msg, currentUserID)
	if err != nil {
		return false, "Memory storage unavailable.", err
	}
	errorMsg := memorySaveErrorMessage(res)
	if errorMsg != "" {
		return false, errorMsg, nil
	}
	return true, "All add to task.", nil
}

func missingRequestedMemoryIDs(requestedMemoryIDs, accessibleMemoryIDs []string) []string {
	if len(requestedMemoryIDs) == 0 {
		return []string{}
	}

	accessibleSet := make(map[string]struct{}, len(accessibleMemoryIDs))
	for _, memoryID := range accessibleMemoryIDs {
		memoryID = strings.TrimSpace(memoryID)
		if memoryID != "" {
			accessibleSet[memoryID] = struct{}{}
		}
	}

	missingIDs := make([]string, 0)
	seenMissing := make(map[string]struct{})
	for _, memoryID := range requestedMemoryIDs {
		memoryID = strings.TrimSpace(memoryID)
		if memoryID == "" {
			continue
		}
		if _, ok := accessibleSet[memoryID]; ok {
			continue
		}
		if _, ok := seenMissing[memoryID]; ok {
			continue
		}
		missingIDs = append(missingIDs, memoryID)
		seenMissing[memoryID] = struct{}{}
	}
	return missingIDs
}

func memorySaveErrorMessage(res *QueueSaveResult) string {
	if res == nil {
		return ""
	}

	var b strings.Builder
	if len(res.NotFound) > 0 {
		b.WriteString(fmt.Sprintf("Memory %v not found.", res.NotFound))
	}
	for _, failed := range res.Failed {
		b.WriteString(fmt.Sprintf("Memory %s failed. Detail: %s", failed.MemoryID, failed.FailMsg))
	}
	return b.String()
}
