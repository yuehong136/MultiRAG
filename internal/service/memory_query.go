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
	"errors"
	"fmt"
	"maps"
	"sort"
	"strconv"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/common"
	"multirag/internal/dao"
	enginetypes "multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service/nlp"
)

const (
	defaultMessageLimit = 10
	defaultMessageTopN  = 5
	maxMessageLimit     = 100
)

func accessibleMemoryQuery(ctx context.Context, userID string) (*gorm.DB, error) {
	if dao.DB == nil {
		return nil, errors.New("memory SQL unavailable")
	}

	return accessibleMemoryScope(dao.DB.WithContext(ctx), userID)
}

// Use the caller's transaction when checking membership after a row lock.
func accessibleMemoryScope(db *gorm.DB, userID string) (*gorm.DB, error) {
	legacy, err := legacyMemoryQuery(db)
	if err != nil {
		return nil, err
	}
	return legacy.
		Joins("JOIN t_ai_users actor ON actor.id=? AND actor.status='1' AND actor.is_active=true", userID).
		Joins("JOIN t_ai_tenants t ON t.id=m.tenant_id AND t.status='1'").
		Where("m.tenant_id=actor.id OR (m.permissions='team' AND EXISTS (SELECT 1 FROM t_ai_user_tenants ut WHERE ut.tenant_id=m.tenant_id AND ut.user_id=actor.id AND ut.status='1' AND ut.role IN ?))", []string{"owner", "admin", "normal"}), nil
}

func (s *MemoryService) filterAccessibleMemories(ctx context.Context, userID string, memoryIDs []string) ([]*entity.Memory, error) {
	ids := splitFilterValues(memoryIDs)
	if len(ids) == 0 {
		return nil, nil
	}
	scope, err := accessibleMemoryQuery(ctx, userID)
	if err != nil {
		return nil, err
	}
	var rows []*entity.Memory
	err = scope.Where("m.id IN ?", ids).Order("m.id").Find(&rows).Error
	if err != nil {
		return nil, err
	}
	for _, row := range rows {
		if _, _, err := enginetypes.MemoryMessageAddress(row.TenantID, row.ID, 0); err != nil {
			return nil, err
		}
	}
	return rows, nil
}

func (s *MemoryService) requireMemoryAccess(ctx context.Context, userID, memoryID string) (*entity.Memory, error) {
	rows, err := s.filterAccessibleMemories(ctx, userID, []string{memoryID})
	if err != nil {
		return nil, err
	}
	if len(rows) != 1 || rows[0].ID != memoryID {
		return nil, ErrMemoryUnavailable
	}
	return rows[0], nil
}

func (s *MemoryService) GetMessageContent(ctx context.Context, userID, memoryID string, messageID int64) (map[string]any, error) {
	memory, err := s.requireMemoryAccess(ctx, userID, memoryID)
	if err != nil {
		return nil, err
	}
	if s.docEngine == nil {
		return nil, errors.New("message store is not initialized")
	}
	index, id, err := enginetypes.MemoryMessageAddress(memory.TenantID, memoryID, messageID)
	if err != nil {
		return nil, err
	}
	data, err := s.docEngine.GetChunk(ctx, index, id, []string{memoryID})
	if errors.Is(err, enginetypes.ErrMemoryMessageNotFound) {
		return nil, ErrMemoryUnavailable
	}
	if err != nil {
		return nil, err
	}
	row, ok := data.(map[string]any)
	if !ok || row["memory_id"] != memoryID || memoryMessageKey(row["message_id"]) != strconv.FormatInt(messageID, 10) {
		return nil, ErrMemoryUnavailable
	}
	if err := s.recheckMessageAccess(ctx, userID, []*entity.Memory{memory}); err != nil {
		return nil, err
	}
	return memoryMessageFromChunk(row, memoryMessageSelectFields()), nil
}

func memoryIndexName(tenantID string) string { return "memory_" + tenantID }

func memorySearchIndexNames(memory *entity.Memory) []string {
	// Infinity resolves the physical per-memory suffix at the engine boundary.
	return []string{memoryIndexName(memory.TenantID)}
}

func memoryFusionWeights(keywordWeight float64) string {
	return fmt.Sprintf("%.6g,%.6g", keywordWeight, 1-keywordWeight)
}

func (s *MemoryService) SearchMessage(ctx context.Context, userID string, filterDict, params map[string]interface{}) ([]map[string]interface{}, common.ErrorCode, error) {
	memoryIDs := splitFilterValues(filterDict["memory_id"])
	memories, err := s.filterAccessibleMemories(ctx, userID, memoryIDs)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if len(memories) == 0 {
		return []map[string]interface{}{}, common.CodeSuccess, nil
	}

	if err := validateMemorySearchModels(memories); err != nil {
		return nil, common.CodeArgumentError, err
	}
	rows, code, err := s.queryMessage(ctx, memories, filterDict, params)
	if err == nil {
		if err = s.recheckMessageAccess(ctx, userID, memories); err != nil {
			return nil, common.CodeServerError, err
		}
	}
	return rows, code, err
}

func (s *MemoryService) GetMessages(ctx context.Context, memoryIDs []string, userID, agentID, sessionID string, limit int) ([]map[string]interface{}, common.ErrorCode, error) {
	memories, err := s.filterAccessibleMemories(ctx, userID, memoryIDs)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if len(memories) == 0 {
		return []map[string]interface{}{}, common.CodeSuccess, nil
	}
	rows, code, err := s.getRecentMessage(ctx, memories, agentID, sessionID, limit)
	if err == nil {
		if err = s.recheckMessageAccess(ctx, userID, memories); err != nil {
			return nil, common.CodeServerError, err
		}
	}
	return rows, code, err
}

func splitFilterValues(values interface{}) []string {
	if values == nil {
		return []string{}
	}

	var list []string

	switch v := values.(type) {
	case string:
		list = []string{v}
	case []string:
		list = v
	case []interface{}:
		for _, x := range v {
			if s, ok := x.(string); ok {
				list = append(list, s)
			}
		}
	default:
		return []string{}
	}

	res := make([]string, 0)
	for _, item := range list {
		if item == "" {
			continue
		}
		parts := strings.Split(item, ",")
		for _, p := range parts {
			p = strings.TrimSpace(p)
			if p != "" {
				res = append(res, p)
			}
		}
	}
	return res
}

func memoryStringParam(value interface{}) string {
	switch typed := value.(type) {
	case string:
		return typed
	case fmt.Stringer:
		return typed.String()
	default:
		if typed == nil {
			return ""
		}
		return fmt.Sprintf("%v", typed)
	}
}

func memoryIntParam(value interface{}, fallback int) int {
	switch typed := value.(type) {
	case int:
		return typed
	case int64:
		return int(typed)
	case float64:
		return int(typed)
	case string:
		if parsed, err := strconv.Atoi(strings.TrimSpace(typed)); err == nil {
			return parsed
		}
	}
	return fallback
}

func memoryFloatParam(value interface{}, fallback float64) float64 {
	switch typed := value.(type) {
	case float64:
		return typed
	case float32:
		return float64(typed)
	case int:
		return float64(typed)
	case int64:
		return float64(typed)
	case string:
		if parsed, err := strconv.ParseFloat(strings.TrimSpace(typed), 64); err == nil {
			return parsed
		}
	}
	return fallback
}

func memoryMessageTextExpr(question string, similarityThreshold float64) *enginetypes.MatchTextExpr {
	matchText := &enginetypes.MatchTextExpr{
		Fields:       []string{"content"},
		MatchingText: question,
		TopN:         100,
		ExtraOptions: map[string]interface{}{"original_query": question},
	}

	queryBuilder := nlp.GetQueryBuilder()
	if queryBuilder == nil {
		queryBuilder = nlp.NewQueryBuilder()
	}
	if built, _ := queryBuilder.Question(question, "messages", similarityThreshold); built != nil {
		matchText.MatchingText = built.MatchingText
		matchText.ExtraOptions = built.ExtraOptions
		if matchText.ExtraOptions == nil {
			matchText.ExtraOptions = map[string]interface{}{}
		}
		matchText.ExtraOptions["original_query"] = question
	}
	matchText.Fields = []string{"content"}
	matchText.TopN = 100
	return matchText
}

func memoryMessageSelectFields() []string {
	return []string{
		"message_id", "message_type", "source_id", "memory_id", "user_id", "agent_id", "session_id",
		"valid_at", "invalid_at", "forget_at", "status", "content",
	}
}

func memoryMessageListFields() []string {
	return []string{
		"message_id", "message_type", "source_id", "memory_id", "user_id", "agent_id", "session_id",
		"valid_at", "invalid_at", "forget_at", "status",
	}
}

func memoryMessageFromChunk(chunk map[string]interface{}, fields []string) map[string]interface{} {
	message := make(map[string]interface{}, len(fields))
	for _, field := range fields {
		if value, ok := chunk[field]; ok {
			if field == "message_id" || field == "source_id" {
				if id, err := strconv.ParseInt(memoryMessageKey(value), 10, 64); err == nil && id > 1<<53-1 {
					value = strconv.FormatInt(id, 10)
				}
			}
			message[field] = value
		}
	}
	return message
}

func memoryMessageKey(value interface{}) string {
	return strings.TrimSpace(fmt.Sprint(value))
}

func memoryEmbeddings(ctx context.Context, memory *entity.Memory, texts []string) ([]models.EmbeddingData, error) {
	provider := NewModelProviderService()
	var model *models.EmbeddingModel
	var err error
	if memory.TenantEmbdID != nil {
		model, err = provider.GetEmbeddingModelByIDWithContext(ctx, memory.TenantID, *memory.TenantEmbdID)
	} else {
		model, err = provider.GetEmbeddingModel(ctx, memory.TenantID, memory.EmbdID)
	}
	if err != nil {
		return nil, err
	}
	return model.Embed(ctx, texts)
}

func (s *MemoryService) memoryMessageDenseExpr(ctx context.Context, question string, memory *entity.Memory, topN int, similarityThreshold float64) (*enginetypes.MatchDenseExpr, error) {
	embeddings, err := memoryEmbeddings(ctx, memory, []string{question})
	if err != nil {
		return nil, err
	}
	if len(embeddings) != 1 || len(embeddings[0].Embedding) == 0 {
		return nil, errors.New("empty memory query embedding")
	}

	vector := embeddings[0].Embedding
	return &enginetypes.MatchDenseExpr{
		VectorColumnName:  fmt.Sprintf("q_%d_vec", len(vector)),
		EmbeddingData:     vector,
		EmbeddingDataType: "float",
		DistanceType:      "cosine",
		TopN:              topN,
		ExtraOptions:      map[string]interface{}{"similarity": similarityThreshold},
	}, nil
}

func (s *MemoryService) getRecentMessage(ctx context.Context, memories []*entity.Memory, agentID, sessionID string, limit int) ([]map[string]any, common.ErrorCode, error) {
	if limit <= 0 {
		limit = defaultMessageLimit
	}
	return s.queryMessage(ctx, memories, map[string]any{"agent_id": agentID, "session_id": sessionID}, map[string]any{"top_n": limit, "recent": true})
}

func (s *MemoryService) queryMessage(ctx context.Context, memories []*entity.Memory, filterDict, params map[string]interface{}) ([]map[string]interface{}, common.ErrorCode, error) {
	if s.docEngine == nil {
		return nil, common.CodeServerError, errors.New("message store is not initialized")
	}

	topN := memoryIntParam(params["top_n"], 5)
	if topN <= 0 {
		topN = defaultMessageTopN
	} else if topN > maxMessageLimit {
		topN = maxMessageLimit
	}
	similarityThreshold := memoryFloatParam(params["similarity_threshold"], 0.2)
	keywordsSimilarityWeight := memoryFloatParam(params["keywords_similarity_weight"], 0.7)
	question := strings.TrimSpace(memoryStringParam(params["query"]))

	filter := memoryMessageNotForgottenCondition()
	for _, key := range []string{"agent_id", "session_id", "user_id"} {
		if value := strings.TrimSpace(memoryStringParam(filterDict[key])); value != "" {
			if key == "session_id" {
				filter[key] = []string{value}
			} else {
				filter[key] = value
			}
		}
	}
	if params["recent"] != true {
		filter["status"] = 1
	}

	var rows []map[string]any
	// Pair each memory with its actual tenant, physical table and model binding.
	// Cross products of authorized IDs and indices can expose a stale foreign row.
	for _, memory := range memories {
		filter["memory_id"] = []string{memory.ID}
		req := &enginetypes.SearchRequest{IndexNames: memorySearchIndexNames(memory), Limit: topN, SelectFields: memoryMessageSelectFields(), Filter: maps.Clone(filter)}
		if question != "" {
			dense, err := s.memoryMessageDenseExpr(ctx, question, memory, topN, similarityThreshold)
			if err != nil {
				return nil, common.CodeServerError, err
			}
			req.MatchExprs = []any{memoryMessageTextExpr(question, similarityThreshold), dense, &enginetypes.FusionExpr{Method: "weighted_sum", TopN: topN, FusionParams: map[string]any{"weights": memoryFusionWeights(keywordsSimilarityWeight)}}}
		} else {
			req.OrderBy = (&enginetypes.OrderByExpr{}).Desc("valid_at")
		}
		result, err := s.docEngine.Search(ctx, req)
		if err != nil {
			return nil, common.CodeServerError, err
		}
		if result == nil {
			continue
		}
		for _, row := range result.Chunks {
			if row["memory_id"] != memory.ID {
				return nil, common.CodeServerError, errors.New("memory search identity changed")
			}
			if v := memoryStringParam(row["forget_at"]); v != "" && v != "-" {
				continue
			}
			rows = append(rows, row)
		}
	}
	sort.SliceStable(rows, func(i, j int) bool {
		if question != "" {
			return memoryFloatParam(rows[i]["_score"], 0) > memoryFloatParam(rows[j]["_score"], 0)
		}
		return memoryStringParam(rows[i]["valid_at"]) > memoryStringParam(rows[j]["valid_at"])
	})
	messages := make([]map[string]any, 0, min(topN, len(rows)))
	for _, row := range rows[:min(topN, len(rows))] {
		messages = append(messages, memoryMessageFromChunk(row, memoryMessageSelectFields()))
	}
	return messages, common.CodeSuccess, nil
}

func (s *MemoryService) GetMemoryMessages(ctx context.Context, userID, memoryID string, agentIDs []string, keywords string, page int, pageSize int) (map[string]interface{}, error) {
	memory, err := s.requireMemoryAccess(ctx, userID, memoryID)
	if err != nil {
		return nil, err
	}

	messages, err := s.listMemoryMessages(ctx, memory, agentIDs, keywords, page, pageSize, false)
	if err != nil {
		return nil, err
	}

	rawMessages, _ := messages["message_list"].([]map[string]interface{})
	agentNames := map[string]string{}
	tasks := map[string]map[string]interface{}{}
	if len(rawMessages) > 0 {
		agentNames, err = s.memoryMessageAgentNames(ctx, memory.TenantID, rawMessages)
		if err != nil {
			return nil, err
		}
		tasks, err = s.memoryMessageTasks(ctx, memoryID, rawMessages)
		if err != nil {
			return nil, err
		}
	}

	for _, message := range rawMessages {
		agentID, _ := message["agent_id"].(string)
		message["agent_name"] = "Unknown"
		if name, ok := agentNames[agentID]; ok {
			message["agent_name"] = name
		}
		message["task"] = map[string]interface{}{}
		if task, ok := tasks[memoryMessageKey(message["message_id"])]; ok {
			message["task"] = task
		}
		if extracts, ok := message["extract"].([]map[string]interface{}); ok {
			for _, extract := range extracts {
				extractAgentID, _ := extract["agent_id"].(string)
				extract["agent_name"] = "Unknown"
				if name, ok := agentNames[extractAgentID]; ok {
					extract["agent_name"] = name
				}
			}
		}
	}

	if err := s.recheckMessageAccess(ctx, userID, []*entity.Memory{memory}); err != nil {
		return nil, err
	}
	return map[string]interface{}{
		"messages":     messages,
		"storage_type": memory.StorageType,
	}, nil
}

func (s *MemoryService) listMemoryMessages(ctx context.Context, memory *entity.Memory, agentIDs []string, keywords string, page int, pageSize int, checkEmpty bool) (map[string]interface{}, error) {
	if s.docEngine == nil {
		return nil, errors.New("message store is not initialized")
	}
	if page <= 0 {
		page = 1
	}
	if pageSize <= 0 {
		pageSize = defaultMessageLimit
	} else if pageSize > maxMessageLimit {
		pageSize = maxMessageLimit
	}

	memoryID := memory.ID
	selectFields := memoryMessageListFields()
	filter := map[string]interface{}{
		"message_type": "raw",
	}
	if checkEmpty {
		// An extracted message without its raw parent still occupies the index.
		delete(filter, "message_type")
		selectFields = []string{"id"}
	}
	if len(agentIDs) > 0 {
		filter["agent_id"] = agentIDs
	}
	if keywords = strings.TrimSpace(keywords); keywords != "" {
		filter["session_id"] = keywords
	}
	filter["memory_id"] = []string{memoryID}
	indexNames := memorySearchIndexNames(memory)

	rawReq := &enginetypes.SearchRequest{
		IndexNames:   indexNames,
		Offset:       (page - 1) * pageSize,
		Limit:        pageSize,
		SelectFields: selectFields,
		Filter:       filter,
		MatchExprs:   []interface{}{},
		OrderBy:      (&enginetypes.OrderByExpr{}).Desc("valid_at"),
	}
	rawResult, err := s.docEngine.Search(ctx, rawReq)
	if err != nil {
		return nil, err
	}

	messages := map[string]interface{}{
		"message_list": []map[string]interface{}{},
		"total_count":  int64(0),
	}
	if checkEmpty && (rawResult == nil || rawResult.Total < 0 || rawResult.Total == 0 && len(rawResult.Chunks) > 0) {
		return nil, errors.New("invalid memory message count")
	}
	if rawResult != nil {
		messages["total_count"] = rawResult.Total
	}
	if checkEmpty || rawResult == nil || rawResult.Total == 0 {
		return messages, nil
	}

	rawMessages := make([]map[string]interface{}, 0, len(rawResult.Chunks))
	sourceIDs := make([]interface{}, 0, len(rawResult.Chunks))
	for _, chunk := range rawResult.Chunks {
		message := memoryMessageFromChunk(chunk, selectFields)
		message["extract"] = []map[string]interface{}{}
		if messageID, ok := message["message_id"]; ok {
			sourceIDs = append(sourceIDs, messageID)
		}
		rawMessages = append(rawMessages, message)
	}

	if len(sourceIDs) > 0 {
		extractReq := &enginetypes.SearchRequest{
			IndexNames:   indexNames,
			Offset:       0,
			Limit:        512,
			SelectFields: selectFields,
			Filter: map[string]interface{}{
				"memory_id": []string{memoryID},
				"source_id": sourceIDs,
			},
			MatchExprs: []interface{}{},
			OrderBy:    (&enginetypes.OrderByExpr{}).Desc("valid_at"),
		}
		extractResult, err := s.docEngine.Search(ctx, extractReq)
		if err != nil {
			return nil, err
		}
		if extractResult != nil && extractResult.Total > 0 {
			groupedExtracts := make(map[string][]map[string]interface{})
			for _, chunk := range extractResult.Chunks {
				if chunk["message_type"] == "raw" {
					continue
				}
				message := memoryMessageFromChunk(chunk, selectFields)
				sourceID := memoryMessageKey(message["source_id"])
				groupedExtracts[sourceID] = append(groupedExtracts[sourceID], message)
			}
			for _, message := range rawMessages {
				messageID := memoryMessageKey(message["message_id"])
				if extracts, ok := groupedExtracts[messageID]; ok {
					message["extract"] = extracts
				}
			}
		}
	}

	messages["message_list"] = rawMessages
	return messages, nil
}

func (s *MemoryService) memoryMessageAgentNames(ctx context.Context, tenantID string, messages []map[string]interface{}) (map[string]string, error) {
	agentIDSet := make(map[string]struct{})
	for _, message := range messages {
		extracts, _ := message["extract"].([]map[string]any)
		messages = append(messages, extracts...)
	}
	for _, message := range messages {
		agentID, _ := message["agent_id"].(string)
		if agentID != "" {
			agentIDSet[agentID] = struct{}{}
		}
	}
	if len(agentIDSet) == 0 {
		return map[string]string{}, nil
	}

	agentIDs := make([]string, 0, len(agentIDSet))
	for agentID := range agentIDSet {
		agentIDs = append(agentIDs, agentID)
	}

	var agents []struct {
		ID    string  `gorm:"column:id"`
		Title *string `gorm:"column:title"`
	}
	if err := dao.DB.WithContext(ctx).Model(&entity.UserCanvas{}).Select("id, title").Where("user_id=? AND id IN ?", tenantID, agentIDs).Scan(&agents).Error; err != nil {
		return nil, err
	}
	agentNames := make(map[string]string, len(agents))
	for _, agent := range agents {
		if agent.Title != nil {
			agentNames[agent.ID] = *agent.Title
		}
	}
	return agentNames, nil
}

func (s *MemoryService) memoryMessageTasks(ctx context.Context, memoryID string, messages []map[string]any) (map[string]map[string]interface{}, error) {
	digests := make([]string, 0, len(messages))
	for _, message := range messages {
		digests = append(digests, memoryMessageKey(message["message_id"]))
	}
	var tasks []struct {
		ID          string  `gorm:"column:id"`
		DocID       string  `gorm:"column:doc_id"`
		FromPage    int64   `gorm:"column:from_page"`
		Progress    float64 `gorm:"column:progress"`
		ProgressMsg *string `gorm:"column:progress_msg"`
		Digest      *string `gorm:"column:digest"`
		ChunkIDs    *string `gorm:"column:chunk_ids"`
		CreateTime  *int64  `gorm:"column:create_time"`
	}
	if err := dao.DB.WithContext(ctx).Model(&entity.Task{}).
		Select("id, doc_id, from_page, progress, progress_msg, digest, chunk_ids, create_time").
		Where("doc_id=? AND digest IN ?", memoryID, digests).
		Order("create_time ASC").
		Scan(&tasks).Error; err != nil {
		return nil, err
	}

	taskByMessageID := make(map[string]map[string]interface{}, len(tasks))
	for _, task := range tasks {
		if task.Digest == nil {
			continue
		}
		digest := strings.TrimSpace(*task.Digest)
		if digest == "" {
			continue
		}
		var progressMsg interface{}
		if task.ProgressMsg != nil {
			progressMsg = *task.ProgressMsg
		}
		var chunkIDs interface{}
		if task.ChunkIDs != nil {
			chunkIDs = *task.ChunkIDs
		}
		var createTime interface{}
		if task.CreateTime != nil {
			createTime = *task.CreateTime
		}
		taskMap := map[string]interface{}{
			"id":           task.ID,
			"doc_id":       task.DocID,
			"from_page":    task.FromPage,
			"progress":     task.Progress,
			"progress_msg": progressMsg,
			"digest":       digest,
			"chunk_ids":    chunkIDs,
			"create_time":  createTime,
		}
		taskByMessageID[digest] = taskMap
	}
	return taskByMessageID, nil
}

// Re-read the ACL and publication state after remote I/O; no SQL connection
// needs to be held while a model or search backend processes a read.
func (s *MemoryService) recheckMessageAccess(ctx context.Context, userID string, memories []*entity.Memory) error {
	ids := make([]string, len(memories))
	for i, m := range memories {
		ids[i] = m.ID
	}
	current, err := s.filterAccessibleMemories(ctx, userID, ids)
	if err != nil {
		return err
	}
	if len(current) != len(memories) {
		return ErrMemoryUnavailable
	}
	for i, m := range current {
		if m.ID != memories[i].ID || m.TenantID != memories[i].TenantID {
			return ErrMemoryUnavailable
		}
	}
	return nil
}

func memoryMessageNotForgottenCondition() map[string]any {
	return map[string]any{"must_not": map[string]any{"exists": "forget_at"}}
}

func memorySearchEmbeddingKey(memory *entity.Memory) string {
	if memory.TenantEmbdID != nil {
		return fmt.Sprintf("binding:%s:%s", memory.TenantID, *memory.TenantEmbdID)
	}
	return "embedding:" + strings.TrimSpace(memory.EmbdID)
}

func validateMemorySearchModels(memories []*entity.Memory) error {
	if len(memories) < 2 {
		return nil
	}
	first := memorySearchEmbeddingKey(memories[0])
	for _, memory := range memories[1:] {
		if memorySearchEmbeddingKey(memory) != first {
			return errors.New("memories use different embedding models")
		}
	}
	return nil
}
