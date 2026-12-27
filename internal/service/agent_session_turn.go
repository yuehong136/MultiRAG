package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/agent/canvas"
	"multirag/internal/agent/component"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

// A Go execution ID can also be a client-provided, Redis-only conversation
// key. Only append to an existing SQL session owned by this actor and agent.
func ownedAgentSession(db *gorm.DB, actorID, canvasID, sessionID string) *gorm.DB {
	return db.Model(&entity.API4Conversation{}).Where("id = ? AND dialog_id = ? AND user_id = ? AND source = ?", sessionID, canvasID, actorID, "agent")
}

func agentTurnQuestion(req *AgentRunRequest) (string, error) {
	if req.Resume == nil {
		if req.Query != "" || len(req.Inputs) == 0 {
			return req.Query, nil
		}
		raw, err := json.Marshal(req.Inputs)
		return string(raw), err
	}
	if s, ok := req.Resume.(string); ok {
		return s, nil
	}
	raw, err := json.Marshal(req.Resume)
	return string(raw), err
}

// Session names are shown in the exploration sidebar. Never substitute
// serialized form inputs, resume payloads or attachment metadata for a query.
func agentSessionTitle(query string) string {
	count := 0
	for offset := range query {
		if count == 250 {
			return query[:offset]
		}
		count++
	}
	return query
}

func agentTurnContent(messages []map[string]any) (string, []map[string]any) {
	var content strings.Builder
	var downloads []component.DownloadInfo
	for _, m := range messages {
		downloads = append(downloads, component.ExtractDownloads(m["downloads"])...)
		// Legacy stored deltas may include the last reasoning token and the
		// end marker together. Keep it inside the span, as in Python's
		// logged_content. Live streams produce separate marker frames.
		if m["end_to_think"] == true && m["start_to_think"] != true {
			text, _ := m["content"].(string)
			content.WriteString(text)
			content.WriteString("</think>")
		} else {
			content.WriteString(AgentMessageText(m))
		}
	}
	return content.String(), component.DownloadMetadata(downloads)
}

func workflowOutputs(content string, downloads []map[string]any) any {
	if len(downloads) == 0 {
		return content
	}
	return map[string]any{"content": content, "downloads": downloads}
}

func appendAgentTurn(session *entity.API4Conversation, question, messageID string, messages []map[string]any, reference map[string]any, generated func(string) bool) error {
	history := []json.RawMessage{}
	if len(session.Message) > 0 {
		if err := json.Unmarshal(session.Message, &history); err != nil {
			return err
		}
	}
	if history == nil {
		history = []json.RawMessage{}
	}
	content, downloads := agentTurnContent(messages)
	now := time.Now().Unix()
	appendMessage := func(role, id, text string) error {
		message := map[string]any{"role": role, "id": id, "content": text, "created_at": now}
		if role == "assistant" && len(messages) > 0 {
			if pause, ok := messages[len(messages)-1]["runtime_pause"].(map[string]any); ok {
				message["runtime_pause"] = pause
			}
		}
		if role == "assistant" && len(downloads) != 0 {
			if generated != nil {
				for _, item := range downloads {
					if id, ok := item["doc_id"].(string); ok && generated(id) {
						item["shared"] = true
					}
				}
			}
			message["downloads"] = downloads
		}
		value, err := json.Marshal(message)
		if err == nil {
			history = append(history, value)
		}
		return err
	}
	if question != "" {
		if err := appendMessage("user", utility.GenerateToken(), question); err != nil {
			return err
		}
	}
	if len(messages) > 0 {
		if err := appendMessage("assistant", messageID, content); err != nil {
			return err
		}
	}
	previous, err := decodeAgentSessionJSON(session.Reference)
	if err != nil {
		return err
	}
	switch previous.(type) {
	case nil, []any, map[string]any:
	default:
		return fmt.Errorf("invalid session reference data")
	}
	refs, err := agentSessionReferences(previous)
	if err != nil {
		return err
	}
	if reference == nil {
		reference = map[string]any{"chunks": []any{}}
	}
	if len(messages) > 0 {
		refs = append(refs, reference)
	}
	if refs == nil {
		refs = []any{}
	}
	encoded, err := json.Marshal(refs)
	if err != nil {
		return err
	}
	session.Message, err = json.Marshal(history)
	if err == nil {
		session.Reference = encoded
	}
	return err
}

// Keep the SQL row locked until the Redis lease holder has decided whether
// cancellation won. A failed or cancelled run must leave no assistant turn.
func finalizeAgentTurn(ctx context.Context, client *redis.Client, runID, token string, record *agentExecutionRecord, req *AgentRunRequest, messageID string, messages []map[string]any, ref map[string]any) (string, error) {
	finalize := func() (string, error) { return finalizeAgentExecution(ctx, client, runID, token, record) }
	if record.Direct || record.SessionID == "" || (record.Status != "succeeded" && record.Status != "waiting") {
		return finalize()
	}
	var status string
	cancelled := errors.New("agent turn cancelled")
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		scoped := func() *gorm.DB { return ownedAgentSession(tx, record.ActorID, record.CanvasID, record.SessionID) }
		snapshot, decodeErr := decodeAgentDSL(record.nextDSL)
		if decodeErr != nil {
			return decodeErr
		}
		var session entity.API4Conversation
		err := scoped().Select("message", "reference").Clauses(clause.Locking{Strength: "UPDATE"}).Take(&session).Error
		if req.createSession {
			// Only an ID issued by this request may create a row. A collision
			// must never append to an unrelated or already existing session.
			if err == nil {
				return errors.New("agent session already exists")
			}
			if !errors.Is(err, gorm.ErrRecordNotFound) {
				return err
			}
			source, name := "agent", agentSessionTitle(req.Query)
			session = entity.API4Conversation{
				ID: record.SessionID, DialogID: record.CanvasID, Name: &name,
				UserID: record.ActorID, ExpUserID: &record.ActorID, Source: &source,
				VersionTitle: req.versionTitle, DSL: snapshot, Message: json.RawMessage("[]"), Reference: json.RawMessage("[]"),
			}
			err = tx.Create(&session).Error
		}
		if err != nil && (!errors.Is(err, gorm.ErrRecordNotFound) || req.shared || req.persistedSession || req.createSession) {
			return err
		}
		if err == nil {
			question, err := agentTurnQuestion(req)
			if err != nil {
				return err
			}
			if err = appendAgentTurn(&session, question, messageID, messages, ref, req.generated); err != nil {
				return err
			}
			result := scoped().Updates(map[string]any{
				"message": session.Message, "reference": session.Reference, "dsl": snapshot,
				"round": gorm.Expr("COALESCE(round, 0) + 1"),
			})
			if result.Error != nil {
				return result.Error
			}
			if result.RowsAffected != 1 {
				return errors.New("agent session update lost")
			}
		}
		status, err = finalize()
		if err == nil && status == "cancelled" {
			return cancelled
		}
		return err
	})
	if errors.Is(err, cancelled) {
		return status, nil
	}
	if err != nil && status == "" {
		record.Status = "failed"
		record.InterruptIDs = nil
		status, finalErr := finalize()
		if finalErr == nil && status == "cancelled" {
			return status, nil
		}
		return status, errors.Join(err, finalErr)
	}
	return status, err
}

// loadAgentSessionDSL distinguishes an unused, client-provided ephemeral key
// from an existing session outside this actor's scope. Never read a foreign DSL.
func loadAgentSessionDSL(ctx context.Context, actorID, canvasID, sessionID string) (json.RawMessage, bool, error) {
	db := dao.DB.WithContext(ctx)
	var row struct{ DSL json.RawMessage }
	err := ownedAgentSession(db, actorID, canvasID, sessionID).Select("dsl").Clauses(clause.Locking{Strength: "SHARE"}).Take(&row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		var count int64
		if err := db.Model(&entity.API4Conversation{}).Where("id = ?", sessionID).Count(&count).Error; err != nil {
			return nil, false, err
		}
		if count > 0 {
			return nil, false, gorm.ErrRecordNotFound
		}
		return nil, false, nil
	}
	if err != nil {
		return nil, false, err
	}
	if len(row.DSL) == 0 || string(row.DSL) == "null" {
		return nil, true, nil
	}
	// Python sessions may encode the object as a JSON string.
	if row.DSL[0] == '"' {
		var text string
		if err := json.Unmarshal(row.DSL, &text); err != nil {
			return nil, false, err
		}
		row.DSL = json.RawMessage(text)
	}
	dsl, err := decodeAgentDSL(row.DSL)
	if err != nil {
		return nil, false, err
	}
	if len(dsl) == 0 {
		return nil, true, nil
	}
	return row.DSL, true, nil
}

// Only an authenticated session may carry history across turns. The editor
// can save a graph after a trial run, including its private inputs and files.
func freshAgentSessionDSL(raw json.RawMessage) (json.RawMessage, error) {
	dsl, err := decodeAgentDSL(raw)
	if err != nil {
		return nil, err
	}
	for _, key := range []string{"history", "memory", "path"} {
		dsl[key] = []any{}
	}
	delete(dsl, "retrieval")
	globals, _ := dsl["globals"].(map[string]any)
	for key := range globals {
		if strings.HasPrefix(key, "sys.") {
			delete(globals, key)
		}
	}
	return json.Marshal(dsl)
}

func prepareAgentTurn(state *canvas.CanvasState, graph *canvas.Canvas, record *agentExecutionRecord, req *AgentRunRequest) {
	state.SetSys("query", record.Input["query"])
	state.Path = graph.Path
	state.SetHistory(graph.History)
	state.SetMemory(graph.Memory)
	state.Retrieval = graph.Retrieval
	for key, value := range graph.Globals {
		switch {
		case strings.HasPrefix(key, "env."):
			state.SetEnv(strings.TrimPrefix(key, "env."), value)
		case key == "sys.history" || key == "sys.conversation_turns":
			state.SetSys(strings.TrimPrefix(key, "sys."), value)
		case !strings.HasPrefix(key, "sys."):
			state.SetGlobal(key, value)
		}
	}
	// Ownership, files and query are request-scoped. Never accept these
	// values from an editable or previously saved graph.
	state.SetSys("files", []any{})
	state.SetSys("file_refs", []any{})
	if record.Direct && req.Resume != nil {
		// The explicit Run API resumes the original checkpoint, without
		// starting another conversation turn.
		return
	}
	var input any = req.Query
	if req.Resume != nil {
		input = req.Resume
		if text, ok := input.(string); ok && text != "" {
			state.SetSys("query", text)
		}
	} else if req.Query == "" && len(req.Inputs) > 0 {
		input = req.Inputs
	}
	state.AppendCurrentUser(input)
	state.AppendSysHistory("user: " + renderUserHistoryValue(input))
	state.IncrementConversationTurns()
}

// persistedAgentDSL snapshots only conversation data. Never put uploaded file
// bodies, temporary audio, model diagnostics or credentials in session history.
func persistedAgentDSL(raw json.RawMessage, state *canvas.CanvasState, messages []map[string]any) (json.RawMessage, error) {
	dsl, err := decodeAgentDSL(raw)
	if err != nil {
		return nil, err
	}
	if len(messages) > 0 {
		content, downloads := agentTurnContent(messages)
		items := make([]any, len(downloads))
		for i, item := range downloads {
			items[i] = item
		}
		payload := map[string]any{"content": content, "downloads": items}
		state.AppendHistory("assistant", payload)
		state.AppendSysHistory("assistant: " + pythonHistoryRepr(payload))
	}
	globals, _ := dsl["globals"].(map[string]any)
	if globals == nil {
		globals = make(map[string]any)
	}
	sys, env, values := state.SnapshotNamespaces()
	for key := range globals {
		if name, ok := strings.CutPrefix(key, "env."); ok {
			if value, ok := env[name]; ok {
				globals[key] = value
			}
		} else if !strings.HasPrefix(key, "sys.") {
			if value, ok := values[key]; ok {
				globals[key] = value
			}
		}
	}
	for _, key := range []string{"user_id", "query", "date", "history", "conversation_turns"} {
		if value, ok := sys[key]; ok {
			globals["sys."+key] = value
		}
	}
	globals["sys.files"] = []any{}
	globals["sys.file_refs"] = []any{}
	dsl["globals"] = globals
	dsl["history"] = canvas.EncodeHistory(state.HistorySnapshot())
	dsl["memory"] = canvas.EncodeMemory(state.MemorySnapshot())
	return json.Marshal(dsl)
}

func renderUserHistoryValue(value any) string {
	switch value := value.(type) {
	case string:
		return value
	case map[string]any:
		var buf strings.Builder
		encoder := json.NewEncoder(&buf)
		encoder.SetEscapeHTML(false)
		if err := encoder.Encode(value); err != nil {
			return fmt.Sprint(value)
		}
		return strings.TrimSuffix(buf.String(), "\n")
	default:
		return pythonHistoryRepr(value)
	}
}

func pythonHistoryRepr(value any) string {
	switch item := value.(type) {
	case nil:
		return "None"
	case string:
		replacer := strings.NewReplacer(
			"\\", "\\\\",
			"'", "\\'",
			"\n", "\\n",
			"\r", "\\r",
			"\t", "\\t",
		)
		return "'" + replacer.Replace(item) + "'"
	case bool:
		if item {
			return "True"
		}
		return "False"
	case map[string]any:
		keys := make([]string, 0, len(item))
		for key := range item {
			keys = append(keys, key)
		}
		sort.Slice(keys, func(i, j int) bool {
			leftPriority := pythonOutputKeyPriority(keys[i])
			rightPriority := pythonOutputKeyPriority(keys[j])
			if leftPriority != rightPriority {
				return leftPriority < rightPriority
			}
			return keys[i] < keys[j]
		})
		parts := make([]string, 0, len(keys))
		for _, key := range keys {
			parts = append(parts, pythonHistoryRepr(key)+": "+pythonHistoryRepr(item[key]))
		}
		return "{" + strings.Join(parts, ", ") + "}"
	case []any:
		parts := make([]string, 0, len(item))
		for _, child := range item {
			parts = append(parts, pythonHistoryRepr(child))
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case []string:
		parts := make([]string, 0, len(item))
		for _, child := range item {
			parts = append(parts, pythonHistoryRepr(child))
		}
		return "[" + strings.Join(parts, ", ") + "]"
	default:
		return fmt.Sprint(item)
	}
}

// pythonOutputKeyPriority reconstructs the order produced by Python's
// ComponentParamBase output dictionaries: declared business outputs first,
// followed by the timing fields added by ComponentBase.invoke(). Message
// declares content then downloads, which is the terminal payload most often
// persisted in conversation history.
func pythonOutputKeyPriority(key string) int {
	switch key {
	case "content":
		return 0
	case "downloads":
		return 1
	case "_created_time":
		return 3
	case "_elapsed_time":
		return 4
	default:
		return 2
	}
}
