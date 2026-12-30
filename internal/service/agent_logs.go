package service

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
	"multirag/internal/agent/component"
	"multirag/internal/common"
)

// Match the queue-independent lifetime of Canvas.tool_use_callback.
const agentToolLogTTL = 10 * time.Minute

type agentLogStep[T any] struct {
	ComponentID string `json:"component_id"`
	Trace       []T    `json:"trace"`
}

type publicAgentCall struct {
	Path        string   `json:"path"`
	ToolName    string   `json:"tool_name"`
	ElapsedTime *float64 `json:"elapsed_time"`
}

func agentLogIndex(canvasID, messageID string) string {
	return "agent-log-task:" + canvasID + ":" + messageID
}
func agentLogKey(runID, messageID string) string { return runID + "-" + messageID + "-logs" }

// One writer per server-created message. Parallel tools can finish together.
// The execution ID (unlike a chat session ID) is never picked by a visitor.
type agentToolLog struct {
	mu                         sync.Mutex
	client                     *redis.Client
	canvasID, runID, messageID string
	steps                      []agentLogStep[component.AgentToolInvocation]
	closed                     bool
}

func (log *agentToolLog) record(ctx context.Context, id string, call component.AgentToolInvocation) {
	log.mu.Lock()
	defer log.mu.Unlock()
	if log.closed || ctx.Err() != nil {
		return
	}
	n := len(log.steps)
	if n == 0 || log.steps[n-1].ComponentID != id {
		log.steps = append(log.steps, agentLogStep[component.AgentToolInvocation]{ComponentID: id})
	}
	step := &log.steps[len(log.steps)-1]
	step.Trace = append(step.Trace, call)
	payload, err := json.Marshal(log.steps)
	if err != nil {
		common.Warn("Could not serialize Agent tool log")
		return
	}
	run, _ := json.Marshal(log.runID)
	ctx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	_, err = log.client.TxPipelined(ctx, func(tx redis.Pipeliner) error {
		tx.Set(ctx, agentLogKey(log.runID, log.messageID), payload, agentToolLogTTL)
		tx.Set(ctx, agentLogIndex(log.canvasID, log.messageID), run, agentToolLogTTL)
		return nil
	})
	if err != nil {
		common.Warn("Could not persist Agent tool log")
	}
}

func (log *agentToolLog) close(discard bool) {
	log.mu.Lock()
	defer log.mu.Unlock()
	log.closed = true
	if !discard || len(log.steps) == 0 {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := log.client.Del(ctx, agentLogIndex(log.canvasID, log.messageID), agentLogKey(log.runID, log.messageID)).Err(); err != nil {
		common.Warn("Could not remove interrupted Agent tool log")
	}
}

// GetAgentLogs restricts private tool arguments and results to the builder.
func (s *AgentService) GetAgentLogs(ctx context.Context, actorID, canvasID, messageID string) (any, common.ErrorCode, error) {
	row, code, err := s.loadAgent(ctx, actorID, canvasID)
	if err != nil {
		return nil, code, err
	}
	if row.UserID != actorID || json.Unmarshal(row.DSL, &row.UserCanvas.DSL) != nil || IsIngestionCanvas(&row.UserCanvas) {
		return nil, common.CodeOperatingError, errors.New("Agent not found or no permission.")
	}
	return readAgentLogs(ctx, s.runClient, canvasID, messageID, false)
}

func readAgentLogs(ctx context.Context, provider agentRedisProvider, canvasID, messageID string, public bool) (any, common.ErrorCode, error) {
	if !agentRunIDPattern.MatchString(messageID) {
		return nil, common.CodeArgumentError, errors.New("Invalid message ID.")
	}
	unavailable := errors.New("Agent log storage is unavailable.")
	client, err := provider()
	if err != nil || client == nil {
		return nil, common.CodeServerError, unavailable
	}
	raw, err := client.Get(ctx, agentLogIndex(canvasID, messageID)).Bytes()
	if errors.Is(err, redis.Nil) {
		return map[string]any{}, common.CodeSuccess, nil
	}
	var task string
	if err != nil || json.Unmarshal(raw, &task) != nil || !agentRunIDPattern.MatchString(task) {
		return nil, common.CodeServerError, unavailable
	}
	raw, err = client.Get(ctx, agentLogKey(task, messageID)).Bytes()
	if errors.Is(err, redis.Nil) {
		return map[string]any{}, common.CodeSuccess, nil
	}
	var steps []agentLogStep[publicAgentCall]
	if err != nil || json.Unmarshal(raw, &steps) != nil || steps == nil {
		return nil, common.CodeServerError, unavailable
	}
	if len(steps) == 0 {
		return map[string]any{}, common.CodeSuccess, nil
	}
	for _, step := range steps {
		if step.ComponentID == "" || len(step.Trace) == 0 {
			return nil, common.CodeServerError, unavailable
		}
		for _, call := range step.Trace {
			if call.ToolName == "" || call.Path == "" || call.ElapsedTime != nil && *call.ElapsedTime < 0 {
				return nil, common.CodeServerError, unavailable
			}
		}
	}
	if public {
		return steps, common.CodeSuccess, nil
	}
	return json.RawMessage(raw), common.CodeSuccess, nil
}
