package types

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var ErrMemoryWriteUnavailable = errors.New("memory message writes are unavailable for this Go store")
var memoryScopeID = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)

// MemoryMessageStore is a separate capability. Chunk writers enforce kb_id and
// cannot safely update the Python message schema, which uses memory_id instead.
type MemoryMessageStore interface {
	ForgetMemoryMessage(context.Context, string, string, int64, time.Time) (bool, error)
}

func MemoryMessageAddress(tenantID, memoryID string, messageID int64) (string, string, error) {
	if !memoryScopeID.MatchString(tenantID) || !memoryScopeID.MatchString(memoryID) || messageID < 0 {
		return "", "", fmt.Errorf("invalid memory message scope")
	}
	return "memory_" + tenantID, fmt.Sprintf("%s_%d", memoryID, messageID), nil
}

var ErrMemoryMessageNotFound = errors.New("memory message not found")

// MemoryMessageID accepts only the canonical physical key in the authorized
// memory. A message index has no kb_id field and must never use a KB fallback.
func MemoryMessageID(index, id string, memoryIDs []string) (int64, error) {
	tenant, ok := strings.CutPrefix(index, "memory_")
	if !ok || len(memoryIDs) != 1 {
		return 0, errors.New("one memory scope required")
	}
	number, err := strconv.ParseInt(strings.TrimPrefix(id, memoryIDs[0]+"_"), 10, 64)
	if err != nil {
		return 0, errors.New("invalid memory message key")
	}
	_, key, err := MemoryMessageAddress(tenant, memoryIDs[0], number)
	if err != nil || id != key {
		return 0, errors.New("invalid memory message scope")
	}
	return number, nil
}

func MemoryStatusUpdate(index, memory string, condition, updates map[string]any) (string, int64, int, error) {
	id, _ := condition["id"].(string)
	status, ok := updates["status"].(int)
	if len(condition) != 1 || len(updates) != 1 || !ok || (status != 0 && status != 1) {
		return "", 0, 0, errors.New("only a single memory message status can be updated")
	}
	number, err := MemoryMessageID(index, id, []string{memory})
	return id, number, status, err
}

// MemoryScope keeps each physical index/table paired with exactly one memory.
func (r *SearchRequest) MemoryScope() (string, error) {
	for _, index := range r.IndexNames {
		tenant, ok := strings.CutPrefix(index, "memory_")
		if !ok {
			continue
		}
		ids, ok := r.Filter["memory_id"].([]string)
		if !ok || len(ids) != 1 || len(r.IndexNames) != 1 || r.KbIDs != nil || r.IncludeUnavailable || r.Kind != SearchKindDefault {
			return "", errors.New("explicit memory search scope required")
		}
		if _, _, err := MemoryMessageAddress(tenant, ids[0], 0); err != nil {
			return "", err
		}
		return ids[0], nil
	}
	return "", nil
}
