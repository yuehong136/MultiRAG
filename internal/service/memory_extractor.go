package service

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"multirag/internal/dao"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/utility"
)

const memoryLeaseTTL = 90 * time.Second
const memoryTimeLayout = "2006-01-02 15:04:05"

var errMemoryReply = errors.New("invalid memory extraction response")

type extractedMemory struct {
	ID        int64  `json:"id"`
	Type      string `json:"message_type"`
	Content   string `json:"content"`
	ValidAt   string `json:"valid_at"`
	InvalidAt string `json:"invalid_at"`
}

// Keep the wall time supplied by the conversation or the provider.
func memoryTimestamp(value string) string {
	for _, layout := range []string{time.RFC3339, "2006-01-02T15:04:05", memoryTimeLayout, time.DateOnly} {
		if parsed, err := time.Parse(layout, strings.TrimSpace(value)); err == nil {
			return parsed.Format(memoryTimeLayout)
		}
	}
	return ""
}

// Bind the raw message contents and the selected model configuration. A
// delayed wake-up cannot cause new content to be sent to a different model.
func memorySourceHash(row map[string]any, mem *entity.Memory, actor string) string {
	values := []any{actor, mem.TenantID, mem.ID, mem.MemoryType, mem.TenantLLMID, mem.LLMID, mem.TenantEmbdID, mem.EmbdID, mem.SystemPrompt, mem.UserPrompt, mem.Temperature}
	for _, key := range []string{"memory_id", "message_id", "source_id", "message_type", "agent_id", "user_id", "session_id", "content", "valid_at"} {
		values = append(values, fmt.Sprint(row[key]))
	}
	data, err := json.Marshal(values)
	if err != nil {
		return ""
	}
	return fmt.Sprintf("%x", sha256.Sum256(data))
}

func parseMemoryExtraction(answer string, kinds []string, reference string) ([]extractedMemory, error) {
	if strings.Contains(answer, "**ERROR**") {
		return nil, errMemoryReply
	}
	start, end := strings.IndexByte(answer, '{'), strings.LastIndexByte(answer, '}')
	if start < 0 || end < start {
		return nil, errMemoryReply
	}
	var groups map[string]json.RawMessage
	if err := json.Unmarshal([]byte(answer[start:end+1]), &groups); err != nil {
		return nil, errMemoryReply
	}
	result := []extractedMemory{}
	for _, kind := range kinds {
		payload, ok := groups[kind]
		if !ok {
			continue
		}
		// Only model-authored text and times are accepted. Never trust source,
		// message, owner or type identifiers from the generated JSON.
		var entries []struct {
			Content   string `json:"content"`
			ValidAt   string `json:"valid_at"`
			InvalidAt string `json:"invalid_at"`
		}
		if json.Unmarshal(payload, &entries) != nil {
			return nil, errMemoryReply
		}
		count := 0
		for _, e := range entries {
			text := strings.TrimSpace(e.Content)
			if text == "" {
				continue
			}
			valid := memoryTimestamp(e.ValidAt)
			if valid == "" {
				valid = reference
			}
			result = append(result, extractedMemory{Type: kind, Content: text, ValidAt: valid, InvalidAt: memoryTimestamp(e.InvalidAt)})
			count++
			if count == 5 {
				break
			}
		}
	}
	return result, nil
}

func extractMemory(ctx context.Context, mem *entity.Memory, raw map[string]any) ([]extractedMemory, error) {
	kinds := getTypesToExtract(dao.GetMemoryTypeHuman(mem.MemoryType))
	if len(kinds) == 0 {
		if mem.MemoryType != int64(dao.MemoryTypeRaw) {
			return nil, ErrMemoryUnavailable
		}
		return []extractedMemory{}, nil
	}
	provider := NewModelProviderService()
	var chat *models.ChatModel
	var err error
	if mem.TenantLLMID != nil {
		chat, err = provider.GetChatModelByIDWithContext(ctx, mem.TenantID, *mem.TenantLLMID)
	} else {
		chat, err = provider.GetChatModel(ctx, mem.TenantID, mem.LLMID)
	}
	if err != nil {
		return nil, err
	}
	system := PromptAssembler{}.AssembleSystemPrompt(kinds)
	if mem.SystemPrompt != nil && strings.TrimSpace(*mem.SystemPrompt) != "" {
		system = *mem.SystemPrompt
	}
	messages := []models.Message{{Role: "system", Content: system}}
	if mem.UserPrompt != nil && strings.TrimSpace(*mem.UserPrompt) != "" {
		messages = append(messages, models.Message{Role: "user", Content: *mem.UserPrompt})
	}
	reference := memoryTimestamp(fmt.Sprint(raw["valid_at"]))
	if reference == "" {
		return nil, ErrMemoryUnavailable
	}
	prompt := fmt.Sprintf("Conversation: %s\nConversation Time: %s\nCurrent Time: %s", raw["content"], reference, time.Now().Format(memoryTimeLayout))
	messages = append(messages, models.Message{Role: "user", Content: prompt})
	reply, err := chat.ChatWithMessages(ctx, messages, map[string]any{"temperature": mem.Temperature}, nil)
	if err != nil {
		return nil, err
	}
	if reply == nil || reply.Answer == nil {
		return nil, errMemoryReply
	}
	return parseMemoryExtraction(*reply.Answer, kinds, reference)
}

func (s *MemoryMessageService) withSource(ctx context.Context, task *entity.MemoryTask, fn func(context.Context, *entity.Memory, map[string]any) error) error {
	return s.memories.withMemoryWrite(ctx, task.ActorID, task.MemoryID, task.SourceID, func(ctx context.Context, mem *entity.Memory) error {
		if mem.TenantID != task.TenantID || task.SourceID <= 0 || task.SourceHash == "" {
			return ErrMemoryUnavailable
		}
		index, id, err := types.MemoryMessageAddress(mem.TenantID, mem.ID, task.SourceID)
		if err != nil {
			return err
		}
		if s.memories.docEngine == nil {
			return types.ErrMemoryWriteUnavailable
		}
		data, err := s.memories.docEngine.GetChunk(ctx, index, id, []string{mem.ID})
		if err != nil {
			return err
		}
		raw, ok := data.(map[string]any)
		if !ok || raw["memory_id"] != mem.ID || raw["message_type"] != "raw" || raw["status"] != true || fmt.Sprint(raw["message_id"]) != fmt.Sprint(task.SourceID) || fmt.Sprint(raw["source_id"]) != "0" || memorySourceHash(raw, mem, task.ActorID) != task.SourceHash {
			return ErrMemoryUnavailable
		}
		if at := raw["forget_at"]; at != nil && at != "" && at != "-" {
			return ErrMemoryUnavailable
		}
		return fn(ctx, mem, raw)
	})
}

func sameMemoryExtraction(got, expected map[string]any) bool {
	for _, key := range []string{"memory_id", "message_id", "source_id", "message_type", "user_id", "agent_id", "session_id", "content", "valid_at", "invalid_at"} {
		if fmt.Sprint(got[key]) != fmt.Sprint(expected[key]) {
			return false
		}
	}
	return true
}

func validateMemoryExtraction(task *entity.MemoryTask, mem *entity.Memory, items []extractedMemory, vectors []models.EmbeddingData) error {
	if len(items) != len(vectors) {
		return errors.New("memory embedding count mismatch")
	}
	seen := map[int64]bool{}
	kinds := getTypesToExtract(dao.GetMemoryTypeHuman(mem.MemoryType))
	for i, item := range items {
		if len(vectors[i].Embedding) == 0 || len(vectors[i].Embedding) != len(vectors[0].Embedding) {
			return errors.New("memory embedding dimension mismatch")
		}
		if seen[item.ID] || item.ID <= 0 || item.ID == task.SourceID || item.Content == "" || !slices.Contains(kinds, item.Type) {
			return ErrMemoryUnavailable
		}
		seen[item.ID] = true
	}

	return nil
}

// The stable message ID is allocated before any extracted write. A create
// conflict after an interrupted write is a success only for the exact record.
func (s *MemoryMessageService) storeMemoryExtraction(ctx context.Context, task *entity.MemoryTask, mem *entity.Memory, raw map[string]any, items []extractedMemory, vectors []models.EmbeddingData) error {
	store, ok := s.memories.docEngine.(memoryAppender)
	if !ok {
		return types.ErrMemoryWriteUnavailable
	}
	if err := validateMemoryExtraction(task, mem, items, vectors); err != nil {
		return err
	}
	for i, item := range items {
		if err := s.tasks.RenewLease(ctx, dao.DB, task, time.Now(), memoryLeaseTTL); err != nil {
			return err
		}
		index, id, err := types.MemoryMessageAddress(mem.TenantID, mem.ID, item.ID)
		if err != nil {
			return err
		}
		row := map[string]any{
			"id": id, "memory_id": mem.ID, "message_id": item.ID, "source_id": task.SourceID, "message_type": item.Type,
			"user_id": raw["user_id"], "agent_id": raw["agent_id"], "session_id": raw["session_id"],
			"content": item.Content, "valid_at": item.ValidAt, "invalid_at": nil, "forget_at": nil, "status": true,
			fmt.Sprintf("q_%d_vec", len(vectors[i].Embedding)): vectors[i].Embedding,
		}
		if item.InvalidAt != "" {
			row["invalid_at"] = item.InvalidAt
		}
		ids, err := store.InsertMemoryMessage(ctx, index, mem.ID, row)
		if err == nil && len(ids) == 1 && ids[0] == id {
			continue
		}
		existing, readErr := s.memories.docEngine.GetChunk(ctx, index, id, []string{mem.ID})
		got, ok := existing.(map[string]any)
		if readErr != nil || !ok || !sameMemoryExtraction(got, row) {
			return errors.New("memory extraction write not confirmed")
		}
	}
	return nil
}

func (s *MemoryMessageService) runMemoryTask(ctx context.Context, task *entity.MemoryTask) error {
	var mem *entity.Memory
	var raw map[string]any
	if err := s.withSource(ctx, task, func(_ context.Context, m *entity.Memory, r map[string]any) error { mem = m; raw = r; return nil }); err != nil {
		return err
	}
	var items []extractedMemory
	switch task.State {
	case entity.MemoryPending:
		var err error
		items, err = extractMemory(ctx, mem, raw)
		if err != nil {
			return err
		}
		for i := range items {
			id, err := generateRawMessageID(ctx, s.counter())
			if err != nil {
				return err
			}
			items[i].ID = id
		}
		checkpoint, err := json.Marshal(items)
		if err != nil {
			return err
		}
		if err := s.tasks.Advance(ctx, dao.DB, task, time.Now(), entity.MemoryExtracted, string(checkpoint), 0); err != nil {
			return err
		}
		task.State = entity.MemoryExtracted
		task.Checkpoint = string(checkpoint)
	case entity.MemoryExtracted:
		if err := json.Unmarshal([]byte(task.Checkpoint), &items); err != nil || items == nil {
			return ErrMemoryUnavailable
		}
	default:
		return ErrMemoryUnavailable
	}
	var vectors []models.EmbeddingData
	if len(items) > 0 {
		texts := make([]string, len(items))
		for i, item := range items {
			texts[i] = item.Content
		}
		var err error
		vectors, err = memoryEmbeddings(ctx, mem, texts)
		if err != nil {
			return err
		}
	}
	return s.withSource(ctx, task, func(ctx context.Context, mem *entity.Memory, raw map[string]any) error {
		if len(items) > 0 {
			if err := s.storeMemoryExtraction(ctx, task, mem, raw, items, vectors); err != nil {
				return err
			}
		}
		return s.tasks.Advance(ctx, dao.DB, task, time.Now(), entity.MemoryCompleted, "", 0)
	})
}

// HandleSaveToMemoryTask receives an opaque wake-up. No authority, model or
// conversation comes from the broker. Only a durable outcome may be acked.
func (s *MemoryMessageService) HandleSaveToMemoryTask(ctx context.Context, id string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if s == nil || s.memories == nil || dao.DB == nil {
		return false, types.ErrMemoryWriteUnavailable
	}
	task, err := s.tasks.Claim(ctx, dao.DB, id, utility.GenerateUUID(), time.Now(), memoryLeaseTTL)
	if err != nil {
		return false, err
	}
	if task == nil {
		return true, nil
	}
	run, stop := context.WithCancel(ctx)
	joined := make(chan struct{})
	go func(lease entity.MemoryTask) {
		defer close(joined)
		ticker := time.NewTicker(memoryLeaseTTL / 3)
		defer ticker.Stop()
		for {
			select {
			case <-run.Done():
				return
			case <-ticker.C:
				if s.tasks.RenewLease(run, dao.DB, &lease, time.Now(), memoryLeaseTTL) != nil {
					stop()
					return
				}
			}
		}
	}(*task)
	defer func() { stop(); <-joined }()
	err = s.runMemoryTask(run, task)
	if err == nil {
		return true, nil
	}
	if errors.Is(err, dao.ErrMemoryLeaseLost) {
		return false, err
	}
	persist, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	now := time.Now()
	state, retryAt := task.State, now.Add(time.Duration(task.Attempts)*5*time.Second).UnixMilli()
	if errors.Is(err, ErrMemoryUnavailable) || errors.Is(err, types.ErrMemoryMessageNotFound) || (task.Attempts >= 3 && ctx.Err() == nil) {
		state, retryAt = entity.MemoryFailed, 0
	}
	if err := s.tasks.Advance(persist, dao.DB, task, now, state, task.Checkpoint, retryAt); err != nil {
		return false, err
	}
	// The durable scanner owns scheduled retries. No private provider error,
	// generated content or user conversation is returned for broker logging.
	return true, nil
}
