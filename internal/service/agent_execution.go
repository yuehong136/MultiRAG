package service

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"

	"multirag/internal/agent/runtime"
	"strings"
	"time"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/compose"
	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"multirag/internal/agent/canvas"
	"multirag/internal/agent/component"
	"multirag/internal/common"
	"multirag/internal/dao"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/parser/parser"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"

	"go.uber.org/zap"
	"gorm.io/gorm"
)

const agentExecutionTTL = 24 * time.Hour
const agentExecutionTimeout = 5 * time.Minute

// Final status, cancellation, checkpoint disposal and lease release share one
// Redis linearization point. JSON payloads are encoded in Go with UseNumber;
// Lua never re-encodes DSL values through cjson's floating-point numbers.
const agentFinalizeScript = `-- multirag.agent.finalize
if redis.call('GET',KEYS[3]) ~= ARGV[1] or redis.call('GET',KEYS[5]) ~= ARGV[6] then return redis.error_reply('agent run lease lost') end
local status = ARGV[4]
local payload = ARGV[2]
if redis.call('EXISTS',KEYS[2]) > 0 then status = 'cancelled'; payload = ARGV[3] end
redis.call('SET',KEYS[1],payload,'PX',ARGV[5])
if status == 'waiting' then
  redis.call('PEXPIRE',KEYS[5],ARGV[5])
else
  redis.call('DEL',KEYS[4],KEYS[5])
end
redis.call('DEL',KEYS[3])
return status`

const agentCancelScript = `-- multirag.agent.cancel
if redis.call('GET',KEYS[5]) ~= ARGV[5] then return 'missing' end
local raw = redis.call('GET',KEYS[1])
if not raw then return 'missing' end
local record = cjson.decode(raw)
if record.actor_id ~= ARGV[1] or record.canvas_id ~= ARGV[2] then return 'missing' end
if record.status ~= 'waiting' and record.status ~= 'running' then return record.status end
redis.call('SET',KEYS[2],'1','PX',ARGV[4])
if redis.call('EXISTS',KEYS[3]) > 0 then return 'active' end
redis.call('SET',KEYS[1],ARGV[3],'PX',ARGV[4])
redis.call('DEL',KEYS[4],KEYS[5])
return 'cancelled'`

type agentRedisProvider func() (*redis.Client, error)
type agentModelResolver func(context.Context, *gorm.DB, string, string) (model.ToolCallingChatModel, error)

func agentRedisClient() (*redis.Client, error) {
	if rc := redisengine.Get(); rc != nil && rc.GetClient() != nil {
		return rc.GetClient(), nil
	}
	return nil, fmt.Errorf("Agent execution requires Redis.")
}

func authorizedAgentChat(ctx context.Context, db *gorm.DB, tenantID, modelID string) (*models.ChatModel, error) {
	provider := NewModelProviderService()
	var bound *models.ChatModel
	var err error
	if modelID == "" {
		bound, err = provider.getChatModel(ctx, db, tenantID, "")
	} else {
		if id, ok := RegisteredSelector(modelID); ok {
			modelID = id
		}
		bound, err = provider.getChatModelByID(ctx, db, tenantID, modelID)
	}
	if err != nil {
		common.Debug("llm credentials: tenant model lookup failed", zap.String("error_type", fmt.Sprintf("%T", err)))
		return nil, fmt.Errorf("Unable to resolve authorized agent model.")
	}
	common.Debug("llm credentials: tenant model resolved", zap.Bool("api_key_present", bound != nil && bound.APIConfig != nil && bound.APIConfig.APIKey != nil && *bound.APIConfig.APIKey != ""))
	return bound, nil
}

func resolveAgentModel(ctx context.Context, db *gorm.DB, tenantID, modelID string) (model.ToolCallingChatModel, error) {
	bound, err := authorizedAgentChat(ctx, db, tenantID, modelID)
	if err != nil {
		return nil, err
	}
	return models.NewEinoChatModel(bound, nil), nil
}

func resolveAgentBrowserModel(ctx context.Context, db *gorm.DB, tenantID, modelID string) (component.BrowserModel, error) {
	bound, err := authorizedAgentChat(ctx, db, tenantID, modelID)
	if err != nil {
		return component.BrowserModel{}, err
	}
	return browserModelFromBinding(tenantID, bound)
}

func browserModelFromBinding(tenantID string, bound *models.ChatModel) (component.BrowserModel, error) {
	var empty component.BrowserModel
	if tenantID == "" || bound == nil || bound.ModelName == nil || strings.TrimSpace(*bound.ModelName) == "" || bound.APIConfig == nil || bound.APIConfig.APIKey == nil || strings.TrimSpace(*bound.APIConfig.APIKey) == "" {
		return empty, errors.New("Browser requires an authorized chat model and key.")
	}
	base, err := bound.OpenAIChatBaseURL()
	if err != nil {
		return empty, err
	}
	return component.BrowserModel{TenantID: tenantID, ModelName: strings.TrimSpace(*bound.ModelName), BaseURL: base, APIKey: *bound.APIConfig.APIKey}, nil
}

// AgentRunRequest is the explicit Go execution API, independent of Python sessions.
// Resume uses the immutable stored DSL and accepts exactly one interrupt target.
type AgentRunRequest struct {
	buffered         bool
	textOnly         bool
	shared           bool
	createSession    bool
	persistedSession bool
	versionTitle     *string
	generated        func(string) bool
	webhookPayload   map[string]any
	chatSnapshot     json.RawMessage
	pinSnapshot      bool
	uploads          []map[string]any
	sessionID        string
	previousRun      string
	Query            string         `json:"query,omitempty"`
	Inputs           map[string]any `json:"inputs,omitempty"`
	VersionID        string         `json:"version_id,omitempty"`
	RunID            string         `json:"run_id,omitempty"`
	InterruptID      string         `json:"interrupt_id,omitempty"`
	Resume           any            `json:"resume,omitempty"`
}

type AgentRunEvent struct {
	Event     string         `json:"event"`
	MessageID string         `json:"message_id"`
	TaskID    string         `json:"task_id"`
	SessionID string         `json:"session_id"`
	CreatedAt int64          `json:"created_at"`
	RunID     string         `json:"run_id"`
	Data      map[string]any `json:"data"`
}

type agentExecutionRecord struct {
	Direct           bool `json:"direct,omitempty"`
	PersistedSession bool `json:"persisted_session,omitempty"`
	nextDSL          json.RawMessage
	PinnedChat       bool            `json:"pinned_chat,omitempty"`
	ActorID          string          `json:"actor_id"`
	SessionID        string          `json:"session_id,omitempty"`
	CanvasID         string          `json:"canvas_id"`
	TenantID         string          `json:"tenant_id"`
	DSL              json.RawMessage `json:"dsl"`
	Input            map[string]any  `json:"input"`
	Files            []any           `json:"files,omitempty"`
	Status           string          `json:"status"`
	InterruptIDs     []string        `json:"interrupt_ids,omitempty"`
}

var agentRunIDPattern = regexp.MustCompile(`^[0-9a-f]{32}$`)

func agentRecordKey(runID string) string { return "agent:execution:" + runID }

func readAgentExecution(ctx context.Context, client *redis.Client, runID, actorID, canvasID string) (*agentExecutionRecord, error) {
	raw, err := client.Get(ctx, agentRecordKey(runID)).Bytes()
	if err != nil {
		return nil, err
	}
	var record agentExecutionRecord
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	if err := d.Decode(&record); err != nil {
		return nil, err
	}
	if record.ActorID != actorID || record.CanvasID != canvasID {
		return nil, redis.Nil
	}
	return &record, nil
}

// Public session IDs can be caller-provided. Share a bounded, hashed alias
// with Python and store only the server-generated execution identifier there.
func activeAgentSessionKey(sessionID string) string {
	digest := sha256.Sum256([]byte(sessionID))
	return "agent-runtime-session:v1:" + hex.EncodeToString(digest[:])
}

func agentExecutionKeys(runID, sessionID string) []string {
	return []string{agentRecordKey(runID), agentRecordKey(runID) + ":cancel", agentRecordKey(runID) + ":lock", "agent:cp:" + runID, activeAgentSessionKey(sessionID)}
}

func finalizeAgentExecution(ctx context.Context, client *redis.Client, runID, token string, record *agentExecutionRecord) (string, error) {
	final := *record
	if (record.Status == "waiting" || record.Status == "succeeded") && len(record.nextDSL) > 0 {
		final.DSL = record.nextDSL
	}
	raw, err := json.Marshal(final)
	if err != nil {
		return "", err
	}
	// A cancelled attempt must not publish a tentative turn in Redis.
	cancelled := *record
	cancelled.Status = "cancelled"
	cancelled.InterruptIDs = nil
	cancelledRaw, err := json.Marshal(cancelled)
	if err != nil {
		return "", err
	}
	return client.Eval(ctx, agentFinalizeScript, agentExecutionKeys(runID, record.SessionID), token, raw, cancelledRaw, record.Status, agentExecutionTTL.Milliseconds(), runID).Text()
}

func releaseAgentExecution(ctx context.Context, client *redis.Client, runID, token string) error {
	return client.Eval(ctx, `if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) else return 0 end`, []string{agentRecordKey(runID) + ":lock"}, token).Err()
}

// Only a bare ID in an Agent node may identify an instance. Resolve to a
// single active chat model before the regular tenant-bound credential lookup.
// A model ID takes precedence even when the model is no longer accessible.
func agentChatReference(ctx context.Context, db *gorm.DB, tenantID, ref string) (string, error) {
	if !models.IsRegisteredModelID(ref) {
		return ref, nil
	}
	var ids []string
	if db == nil {
		return "", errors.New("Agent chat database unavailable")
	}
	err := db.WithContext(ctx).Model(&entity.TenantModel{}).
		Joins("JOIN tenant_model_instance i ON i.id = tenant_model.instance_id AND i.provider_id = tenant_model.provider_id").
		Joins("JOIN tenant_model_provider p ON p.id = i.provider_id").
		Where("p.tenant_id = ? AND i.status = ? AND tenant_model.status = ?", tenantID, "active", "active").
		Where("(tenant_model.model_type & ?) <> 0", int(entity.ModelTypeChat)).
		Where("(tenant_model.id = ? OR (i.id = ? AND NOT EXISTS (SELECT 1 FROM tenant_model AS exact WHERE exact.id = ?)))", ref, ref, ref).
		Limit(2).Pluck("tenant_model.id", &ids).Error
	if err != nil || len(ids) != 1 {
		return "", errors.New("unable to resolve a unique authorized Agent chat model")
	}
	return ids[0], nil
}

// WithAgentModels binds model lookup to the already authorized execution
// tenant for both the full workflow and single-component debug.
func (s *AgentService) WithAgentModels(ctx context.Context, tenantID string) context.Context {
	ctx = component.WithBrowserModelResolver(ctx, func(callCtx context.Context, db *gorm.DB, id string) (component.BrowserModel, error) {
		return resolveAgentBrowserModel(callCtx, db, tenantID, id)
	})
	ctx = component.WithAgentChatResolver(ctx, func(callCtx context.Context, db *gorm.DB, id string) (model.ToolCallingChatModel, error) {
		resolved, err := agentChatReference(callCtx, db, tenantID, id)
		if err != nil {
			return nil, err
		}
		return s.modelResolver(callCtx, db, tenantID, resolved)
	})
	ctx = component.WithModelResolver(ctx, func(callCtx context.Context, db *gorm.DB, id string) (model.ToolCallingChatModel, error) {
		return s.modelResolver(callCtx, db, tenantID, id)
	})
	return ctx
}

// RunAgent authorizes SQL access before touching execution metadata or models.
// The Redis lease serializes resume across processes; each invocation is bounded.
func (s *AgentService) RunAgent(ctx context.Context, actorID, canvasID string, req *AgentRunRequest) (<-chan AgentRunEvent, common.ErrorCode, error) {
	row, code, err := s.loadAgent(ctx, actorID, canvasID)
	if err != nil {
		return nil, code, err
	}
	if isIngestionCategory(row.CanvasCategory) {
		return nil, common.CodeArgumentError, errors.New("Document processing requires an ingestion pipeline.")
	}
	if req == nil {
		return nil, common.CodeArgumentError, fmt.Errorf("Run request is required.")
	}
	if len(req.Query) > 1<<20 {
		return nil, common.CodeArgumentError, fmt.Errorf("Query is too large.")
	}
	if req.RunID != "" && !agentRunIDPattern.MatchString(req.RunID) {
		return nil, common.CodeArgumentError, fmt.Errorf("Invalid run_id.")
	}
	if s.runClient == nil || s.modelResolver == nil {
		return nil, common.CodeNotImplemented, fmt.Errorf("Agent execution is not configured.")
	}
	client, err := s.runClient()
	if err != nil || client == nil {
		return nil, common.CodeConnectionError, fmt.Errorf("Agent execution requires Redis.")
	}
	runID := req.RunID
	var record *agentExecutionRecord
	if runID == "" {
		if req.InterruptID != "" || req.Resume != nil {
			return nil, common.CodeArgumentError, fmt.Errorf("Resume requires run_id and interrupt_id.")
		}
		runID = s.runID()
		rawDSL := row.DSL
		if len(req.chatSnapshot) > 0 {
			rawDSL = req.chatSnapshot
		}
		if req.VersionID != "" {
			var version struct {
				DSL   json.RawMessage
				Title *string
			}
			if err := dao.DB.WithContext(ctx).Model(&entity.UserCanvasVersion{}).Select("dsl", "title").Where("id = ? AND user_canvas_id = ?", req.VersionID, canvasID).First(&version).Error; err != nil {
				return nil, common.CodeNotFound, fmt.Errorf("Agent version not found.")
			}
			rawDSL = version.DSL
			req.versionTitle = version.Title
		}
		if req.sessionID != "" && len(req.chatSnapshot) == 0 {
			rawDSL, err = freshAgentSessionDSL(rawDSL)
			if err != nil {
				return nil, common.CodeDataError, errors.New("Invalid agent session template.")
			}
		}
		input := map[string]any{}
		for k, v := range req.Inputs {
			if k == "state" || strings.HasPrefix(k, "__") || k == "user_id" || k == "tenant_id" || k == "webhook_payload" {
				return nil, common.CodeArgumentError, fmt.Errorf("Reserved input field.")
			}
			input[k] = v
		}
		if req.webhookPayload != nil {
			input["webhook_payload"] = req.webhookPayload
		}
		input["query"] = req.Query
		input["user_id"] = actorID
		record = &agentExecutionRecord{Direct: req.sessionID == "", PersistedSession: req.persistedSession || req.createSession, PinnedChat: req.pinSnapshot, SessionID: req.sessionID, ActorID: actorID, CanvasID: canvasID, TenantID: row.UserID, DSL: rawDSL, Input: input, Status: "running"}
	} else {
		if req.InterruptID == "" || req.Resume == nil || req.VersionID != "" || req.Query != "" || len(req.Inputs) > 0 {
			return nil, common.CodeArgumentError, fmt.Errorf("Resume accepts run_id, interrupt_id and resume data only.")
		}
		record, err = readAgentExecution(ctx, client, runID, actorID, canvasID)
		if errors.Is(err, redis.Nil) {
			return nil, common.CodeNotFound, fmt.Errorf("Agent run not found.")
		}
		if err != nil {
			return nil, common.CodeConnectionError, fmt.Errorf("Unable to read agent run.")
		}
		// Pre-session direct runs have an empty session_id. Never allow an
		// explicit run_id to bypass a chat's authenticated session binding.
		if record.TenantID != row.UserID || (record.SessionID != req.sessionID && !(req.sessionID == "" && record.Direct)) {
			return nil, common.CodeNotFound, fmt.Errorf("Agent run not found.")
		}
	}
	if record.SessionID == "" {
		record.Direct = true
		record.SessionID = utility.GenerateToken()
	}
	graph, err := decodeExecutableCanvas(record.DSL)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	runCtx, cancel := context.WithTimeout(ctx, agentExecutionTimeout)
	runCtx = tokenizer.WithRunUsage(runCtx)
	runCtx = component.WithAttachmentOwner(runCtx, actorID)
	var saver component.MemorySaver
	// A shared bot authenticates the canvas owner for access, but its visitor
	// cannot write memories as that owner. Shadow any inherited writer too.
	if !req.shared {
		saver = agentMemorySaver{
			memories: s.memoryService, actorID: actorID, canvasID: canvasID, sessionID: record.SessionID,
		}
	}
	runCtx = component.WithMemorySaver(runCtx, saver)
	if req.textOnly || req.webhookPayload != nil {
		runCtx = component.WithoutMessageAudio(runCtx)
	}
	if req.shared {
		runCtx, req.generated = component.TrackGeneratedAttachments(runCtx)
	}
	runCtx = tokenizer.WithRunAttrs(runCtx, &tokenizer.RunAttrs{SessionID: record.SessionID, UserID: actorID})
	// Runs are tracked against the resource owner. An interactive team run
	// uses the caller's model credentials. A pinned session retains its
	// published resource tenant across turns and checkpoint resumes.
	tenantID := actorID
	if record.PinnedChat {
		tenantID = record.TenantID
	}
	if runtime.ComponentDB(runCtx) == nil {
		runCtx = runtime.WithComponentDB(runCtx, dao.DB)
	}
	runCtx = s.WithAgentModels(runCtx, tenantID)
	state := canvas.NewCanvasState(runID, record.SessionID)
	state.SetSys("agent_id", canvasID)
	state.SetSys("session_id", record.SessionID)
	state.SetSys("tenant_id", tenantID)
	state.SetSys("user_id", actorID)
	prepareAgentTurn(state, graph, record, req)
	runCtx = canvas.WithState(runCtx, state)
	store := canvas.NewRedisCheckPointStoreWithClient(client, agentExecutionTTL)
	common.Debug("RunAgent root", zap.String("canvas", canvasID), zap.String("run", runID), zap.Int("input_keys", len(record.Input)))
	compiled, err := canvas.Compile(runCtx, graph, canvas.WithCheckPointStore(store))
	if err != nil {
		common.Debug("RunAgent compile err", zap.String("run", runID), zap.String("type", fmt.Sprintf("%T", err)))
		cancel()
		return nil, common.CodeNotImplemented, fmt.Errorf("Agent DSL cannot execute: %w", err)
	}
	// File references belong to the authenticated uploader, even on a team canvas.
	// Save the resolved values once so a paused run resumes its original input.
	if len(req.uploads) > 0 {
		files, err := NewAttachmentService().ParseAgentUploads(runCtx, actorID, req.uploads, beginLayoutRecognize(graph))
		if err != nil {
			cancel()
			switch {
			case errors.Is(err, ErrAgentFileUnavailable):
				return nil, common.CodeNotFound, ErrAgentFileUnavailable
			case errors.Is(err, parser.ErrUnsupported):
				return nil, common.CodeNotImplemented, errors.New("Agent attachment format is unavailable.")
			default:
				return nil, common.CodeDataError, errors.New("Unable to read or parse agent attachment.")
			}
		}
		record.Files = files
	}
	if len(record.Files) > 0 {
		state.SetSys("files", record.Files)
	}
	token := uuid.NewString()
	claimed, err := client.SetNX(ctx, agentRecordKey(runID)+":lock", token, agentExecutionTimeout+time.Minute).Result()
	if err != nil || !claimed {
		cancel()
		return nil, common.CodeConflict, fmt.Errorf("Agent run is already active or unavailable.")
	}
	fail := func(code common.ErrorCode, message string) (<-chan AgentRunEvent, common.ErrorCode, error) {
		cancel()
		_ = releaseAgentExecution(ctx, client, runID, token)
		return nil, code, errors.New(message)
	}
	if req.RunID != "" {
		sessionID := record.SessionID
		record, err = readAgentExecution(ctx, client, runID, actorID, canvasID)
		if err != nil || record.TenantID != row.UserID || (record.SessionID != "" && record.SessionID != sessionID) || record.Status != "waiting" || !slices.Contains(record.InterruptIDs, req.InterruptID) {
			return fail(common.CodeConflict, "Agent run is not waiting for this interrupt.")
		}
		if record.SessionID == "" {
			record.Direct = true
			record.SessionID = sessionID
		}
		runCtx = compose.ResumeWithData(runCtx, req.InterruptID, req.Resume)
	}
	if requested, e := client.Exists(ctx, agentRecordKey(runID)+":cancel").Result(); e != nil || requested > 0 {
		return fail(common.CodeConflict, "Agent run was cancelled or is unavailable.")
	}
	record.Status = "running"
	record.InterruptIDs = nil
	if err = claimAgentTurn(ctx, client, runID, token, record, req); errors.Is(err, redis.TxFailedErr) {
		return fail(common.CodeConflict, "Agent session has another active turn.")
	}
	if err != nil {
		return fail(common.CodeConnectionError, "Unable to persist agent run.")
	}
	out := make(chan AgentRunEvent, 8)
	go func() {
		defer close(out)
		defer cancel()
		defer func() {
			cleanup, done := context.WithTimeout(context.Background(), 5*time.Second)
			defer done()
			_ = releaseAgentExecution(cleanup, client, runID, token)
		}()
		messageID := utility.GenerateToken()
		emit := func(event string, data map[string]any) {
			if data == nil {
				data = map[string]any{}
			}
			if record.PinnedChat && (event == "node_started" || event == "node_finished") {
				delete(data, "inputs")
			}
			timer := time.NewTimer(time.Second)
			defer timer.Stop()
			select {
			case out <- AgentRunEvent{Event: event, RunID: runID, Data: data, MessageID: messageID, TaskID: record.SessionID, SessionID: record.SessionID, CreatedAt: time.Now().Unix()}:
			case <-ctx.Done():
			case <-timer.C:
				common.Warn("Agent event delivery timed out", zap.String("run", runID), zap.String("event", event))
				cancel()
			}
		}
		watchDone := make(chan struct{})
		go func() {
			defer close(watchDone)
			ticker := time.NewTicker(100 * time.Millisecond)
			defer ticker.Stop()
			for {
				select {
				case <-runCtx.Done():
					return
				case <-ticker.C:
					requested, e := client.Exists(runCtx, agentRecordKey(runID)+":cancel").Result()
					if e != nil || requested > 0 {
						cancel()
						return
					}
				}
			}
		}()
		emit("workflow_started", nil)
		input := record.Input
		if req.RunID != "" {
			input = nil
		}
		trace := &agentToolLog{client: client, canvasID: canvasID, runID: runID, messageID: messageID}
		executionCtx := component.WithInvocationRecorder(runCtx, trace.record)
		streamCtx, delivery := newAgentDelivery(executionCtx, graph, !req.buffered && req.webhookPayload == nil, emit)
		result := canvas.Run(canvas.WithRunMeta(streamCtx, emit), compiled, graph, state, runID, input)
		if err := delivery.complete(&result, state); err != nil {
			result = canvas.RunResult{Status: "failed", Event: "error", Data: map[string]any{"message": "Unable to finalize the Agent answer."}}
		}
		if runCtx.Err() != nil && (result.Status == "succeeded" || result.Status == "waiting") {
			result = canvas.RunResult{Status: "cancelled", Event: "cancelled"}
		}
		if !record.Direct && (result.Status == "succeeded" || result.Status == "waiting") {
			// The visible transcript concatenates all emitted segments. A
			// completed DSL turn records the final component's output, while
			// an interrupted turn records the partial answer so far.
			history := result.Messages
			if result.Status == "succeeded" && len(history) > 1 {
				history = history[len(history)-1:]
			}
			next, err := persistedAgentDSL(record.DSL, state, history)
			if err != nil {
				result = canvas.RunResult{Status: "failed", Event: "error", Data: map[string]any{"message": "Unable to save the Agent session."}}
			} else {
				record.nextDSL = next
			}
		}
		record.Status = result.Status
		record.InterruptIDs = result.InterruptIDs
		event, data := result.Event, result.Data
		persistCtx, done := context.WithTimeout(context.Background(), 5*time.Second)
		ref := state.GetRetrievalReference()
		status, err := finalizeAgentTurn(persistCtx, client, runID, token, record, req, messageID, result.Messages, ref)
		trace.close(err != nil || status == "cancelled")
		if err != nil {
			common.Warn("RunAgent finalize failed", zap.String("run", runID), zap.String("type", fmt.Sprintf("%T", err)))
			event = "error"
			data = map[string]any{"message": "Unable to persist execution status."}
		} else if status == "cancelled" {
			event = "cancelled"
			data = nil
		} else if status == "succeeded" {
			content, downloads := agentTurnContent(result.Messages)
			data["outputs"] = workflowOutputs(content, downloads)
			prompt, completion, total, calls := tokenizer.GetRunUsage(runCtx).Snapshot()
			data["usage"] = map[string]int{"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total, "calls": calls}
			delivery.publish(result.Messages, ref, emit)
		} else if status == "waiting" {
			delivery.publish(result.Messages, ref, emit)
		}
		done()
		emit(event, data)
		cancel()
		<-watchDone
	}()
	return out, common.CodeSuccess, nil
}

// claimAgentTurn binds cancellation before the first event. The public
// alias tracks a live execution only. The scoped session pointer also keeps
// successful chat history; direct runs never allocate chat rows.
func claimAgentTurn(ctx context.Context, client *redis.Client, runID, token string, record *agentExecutionRecord, req *AgentRunRequest) error {
	raw, err := json.Marshal(record)
	if err != nil {
		return err
	}
	alias := activeAgentSessionKey(record.SessionID)
	keys := agentExecutionKeys(runID, record.SessionID)
	session := agentSessionKey(record.ActorID, record.CanvasID, record.SessionID)
	if !record.Direct {
		keys = append(keys, session)
	}
	return client.Watch(ctx, func(tx *redis.Tx) error {
		lock, err := tx.Get(ctx, keys[2]).Result()
		if err != nil && !errors.Is(err, redis.Nil) {
			return err
		}
		if lock != token {
			return redis.TxFailedErr
		}
		if n, err := tx.Exists(ctx, keys[1]).Result(); err != nil {
			return err
		} else if n != 0 {
			return redis.TxFailedErr
		}
		active, err := tx.Get(ctx, alias).Result()
		if err != nil && !errors.Is(err, redis.Nil) {
			return err
		}
		if active != "" && (req.RunID == "" || active != runID) {
			return redis.TxFailedErr
		}
		if !record.Direct {
			previous, err := tx.Get(ctx, session).Result()
			if err != nil && !errors.Is(err, redis.Nil) {
				return err
			}
			if previous != req.previousRun {
				return redis.TxFailedErr
			}
		}
		_, err = tx.TxPipelined(ctx, func(pipe redis.Pipeliner) error {
			pipe.Set(ctx, keys[0], raw, agentExecutionTTL)
			pipe.Set(ctx, alias, runID, agentExecutionTimeout+time.Minute)
			if !record.Direct {
				pipe.Set(ctx, session, runID, agentExecutionTTL)
			}
			return nil
		})
		return err
	}, keys...)
}

// cancelAgentTurn rechecks current ACLs. The Lua comparison prevents a late
// cancellation from deleting a newer turn's checkpoint or session alias.
func (s *TaskService) cancelAgentTurn(ctx context.Context, actorID, sessionID, runID string) error {
	raw, err := s.redis.Get(ctx, agentRecordKey(runID)).Bytes()
	if errors.Is(err, redis.Nil) {
		return nil
	}
	if err != nil {
		return err
	}
	var record agentExecutionRecord
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	if err := d.Decode(&record); err != nil {
		return err
	}
	if record.ActorID != actorID || record.SessionID != sessionID {
		return ErrTaskForbidden
	}
	row, err := dao.NewUserCanvasVersionDAO().AccessibleCanvas(ctx, dao.DB, actorID, record.CanvasID)
	if errors.Is(err, gorm.ErrRecordNotFound) || err == nil && row.UserID != record.TenantID {
		return ErrTaskForbidden
	}
	if err != nil {
		return err
	}
	record.Status = "cancelled"
	record.InterruptIDs = nil
	cancelled, err := json.Marshal(record)
	if err != nil {
		return err
	}
	return s.redis.Eval(ctx, agentCancelScript, agentExecutionKeys(runID, sessionID), actorID, record.CanvasID, cancelled, agentExecutionTTL.Milliseconds(), runID).Err()
}

func agentSessionKey(actorID, canvasID, sessionID string) string {
	encoded, _ := json.Marshal([]string{actorID, canvasID, sessionID})
	digest := sha256.Sum256(encoded)
	return "agent:chat:" + hex.EncodeToString(digest[:])
}

// AgentAudioOutput selects configured speech or text-only delivery. Omission
// keeps the canvas settings. Complete (non-streaming) replies are always text.
type AgentAudioOutput string

func (mode *AgentAudioOutput) UnmarshalJSON(raw []byte) error {
	var value string
	if err := json.Unmarshal(raw, &value); err != nil || (value != "configured" && value != "none") {
		return errors.New("audio_output must be configured or none")
	}
	*mode = AgentAudioOutput(value)
	return nil
}

func beginLayoutRecognize(graph *canvas.Canvas) string {
	if graph == nil {
		return ""
	}
	// A malformed canvas with multiple Begin nodes should never select a
	// parser at random. Prefer the canonical root, then the first by ID.
	var id, layout string
	for key, node := range graph.Components {
		if !strings.EqualFold(node.Obj.ComponentName, "Begin") {
			continue
		}
		if id == "" || key < id || key == "begin" {
			id = key
			layout, _ = node.Obj.Params["layout_recognize"].(string)
			if key == "begin" {
				break
			}
		}
	}
	return layout
}

// AgentChatRunRequest carries the authenticated chat endpoint's run options.
type AgentChatRunRequest struct {
	issuedSessionID        string
	AudioOutput            AgentAudioOutput
	Buffered               bool
	shared                 bool
	SessionID              string
	Query                  string
	Inputs                 map[string]any
	Files                  []map[string]any
	RequireExistingSession bool
	Release                *bool
}

// EnsureSessionID records which keys the service itself issued. A caller's
// arbitrary key may identify an ephemeral run but cannot create a SQL row.
func (r *AgentChatRunRequest) EnsureSessionID() {
	if r.SessionID == "" {
		r.SessionID = utility.GenerateToken()
		r.issuedSessionID = r.SessionID
	}
}

// RunAgentChat resolves the session to an immutable active run. A completed
// turn gets a fresh run ID. A waiting turn resumes the displayed input.
func (s *AgentService) RunAgentChat(ctx context.Context, actorID, canvasID string, chat AgentChatRunRequest) (<-chan AgentRunEvent, common.ErrorCode, error) {
	row, code, err := s.loadAgent(ctx, actorID, canvasID)
	if err != nil {
		return nil, code, err
	}
	if isIngestionCategory(row.CanvasCategory) {
		return nil, common.CodeArgumentError, errors.New("Document processing requires an ingestion pipeline.")
	}
	chat.EnsureSessionID()
	sessionID := chat.SessionID
	if len(sessionID) > 256 {
		return nil, common.CodeArgumentError, errors.New("Invalid agent session.")
	}
	if s.runClient == nil {
		return nil, common.CodeConnectionError, errors.New("Agent execution requires Redis.")
	}
	client, err := s.runClient()
	if err != nil || client == nil {
		return nil, common.CodeConnectionError, errors.New("Agent execution requires Redis.")
	}
	previous, err := client.Get(ctx, agentSessionKey(actorID, canvasID, sessionID)).Result()
	if err != nil && !errors.Is(err, redis.Nil) {
		return nil, common.CodeConnectionError, errors.New("Unable to read agent session.")
	}
	req := &AgentRunRequest{
		buffered: chat.Buffered, textOnly: chat.Buffered || chat.AudioOutput == "none",
		shared: chat.shared, createSession: chat.issuedSessionID == sessionID,
		pinSnapshot: chat.Release != nil || chat.RequireExistingSession, sessionID: sessionID,
		previousRun: previous, Query: chat.Query, Inputs: chat.Inputs, uploads: chat.Files,
	}
	if !req.createSession {
		dsl, found, err := loadAgentSessionDSL(ctx, actorID, canvasID, sessionID)
		if errors.Is(err, gorm.ErrRecordNotFound) || err == nil && !found && (chat.RequireExistingSession || chat.shared) {
			return nil, common.CodeNotFound, errors.New("Agent session not found.")
		}
		if err != nil {
			return nil, common.CodeServerError, errors.New("Unable to read agent session.")
		}
		req.persistedSession = found
		req.chatSnapshot = dsl
	}
	if previous != "" {
		record, err := readAgentExecution(ctx, client, previous, actorID, canvasID)
		if err != nil && !errors.Is(err, redis.Nil) {
			return nil, common.CodeConnectionError, errors.New("Unable to read agent run.")
		}
		if record != nil {
			if record.SessionID != sessionID {
				return nil, common.CodeConflict, errors.New("Agent session binding changed.")
			}
			if record.PersistedSession && !req.persistedSession {
				return nil, common.CodeNotFound, errors.New("Agent session not found.")
			}
			if record.PinnedChat {
				req.pinSnapshot = true
			}
			if !req.persistedSession && (record.Status == "succeeded" || record.PinnedChat) {
				req.chatSnapshot = record.DSL
			}
			switch record.Status {
			case "running":
				// A crashed process cannot outlive its execution lease. A
				// subsequent claim also compares the scoped pointer and alias.
				if held, err := client.Exists(ctx, agentRecordKey(previous)+":lock").Result(); err != nil {
					return nil, common.CodeConnectionError, errors.New("Unable to read agent lease.")
				} else if held != 0 {
					return nil, common.CodeConflict, errors.New("Agent session has an active run.")
				}
			case "waiting":
				if len(record.InterruptIDs) == 0 {
					return nil, common.CodeConflict, errors.New("Agent session has no resumable input.")
				}
				if len(chat.Files) > 0 {
					return nil, common.CodeArgumentError, errors.New("Run attachments must be supplied at the start of a run.")
				}
				req.RunID, req.InterruptID, req.Resume = previous, record.InterruptIDs[0], chat.Query
				if len(chat.Inputs) > 0 {
					req.Resume = chat.Inputs
					req.Inputs = nil
				}
				req.Query = ""
			}
		}
	}
	if req.RunID == "" && len(req.chatSnapshot) == 0 && (chat.Release == nil || *chat.Release) {
		var published struct{ ID string }
		result := dao.DB.WithContext(ctx).Model(&entity.UserCanvasVersion{}).Select("id").Where("user_canvas_id = ? AND release = ?", canvasID, true).Order("update_time DESC").Order("id DESC").Limit(1).Find(&published)
		if result.Error != nil {
			return nil, common.CodeServerError, errors.New("Unable to load agent version.")
		}
		if chat.Release != nil && *chat.Release && published.ID == "" {
			return nil, common.CodeNotFound, errors.New("Published agent version not found.")
		}
		req.VersionID = published.ID
	}
	return s.RunAgent(ctx, actorID, canvasID, req)
}
