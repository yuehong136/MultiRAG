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

package pipeline

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"sort"
	"strings"
	"time"

	"multirag/internal/agent/canvas"
	_ "multirag/internal/agent/component"
	"multirag/internal/agent/runtime"
	"multirag/internal/common"
	"multirag/internal/dao"
	redis2 "multirag/internal/engine/redis"
	"multirag/internal/ingestion/component/globals"
	"multirag/internal/utility"

	"github.com/cloudwego/eino/compose"
	"go.uber.org/zap"
)

// Pipeline is a compiled ingestion canvas plus task-scoped metadata.
type Pipeline struct {
	sink          ProgressSink
	taskID        string
	documentID    string
	attemptID     string
	canvas        *canvas.Canvas
	definition    [sha256.Size]byte
	store         canvas.CheckPointStore // optional injected; nil -> resolve at Run
	tracker       *canvas.RunTracker     // optional injected; nil -> resolve at Run
	requireResume bool
	factory       runtime.ComponentFactory // optional instance-scoped component factory
}

// ErrResumeUnavailable signals a missing checkpoint store in strict mode.
var ErrResumeUnavailable = errors.New("resume unavailable: no checkpoint store (Redis down or not configured)")

// PipelineOption mutates a Pipeline before Run. Used to inject test doubles
// (in-memory store / miniredis tracker) or dedicated Redis pools.
type PipelineOption func(*Pipeline)

// ProgressEvent is a structured component lifecycle event emitted by the
// pipeline to a ProgressSink. The pipeline fills the task/document/component
// identity and phase/status message; the sink caches the denominator (total)
// from OnComponentTotal and needs no canvas knowledge.
type ProgressEvent struct {
	ComponentIndex int
	TaskID         string
	DocumentID     string
	Component      string
	Message        string
	Phase          int
}

// ProgressSink receives pipeline progress for durable persistence. It is the
// single channel through which the pipeline reports component lifecycle
// events and the component-total denominator; the pipeline itself never
// touches the DAO layer. Implementations live in the orchestration layer
// (internal/ingestion/service). A nil sink is valid: events are dropped and
// the pipeline stays DB-independent (unit tests, headless runs).
type ProgressSink interface {
	OnComponentTotal(ctx context.Context, taskID string, total int)
	OnComponentProgress(ctx context.Context, ev ProgressEvent)
}

// WithProgressSink injects a sink that receives component progress events
// and the component-total denominator. When unset, the pipeline drops
// progress events and stays DB-independent.
func WithProgressSink(s ProgressSink) PipelineOption {
	return func(p *Pipeline) { p.sink = s }
}

// WithCheckPointStore injects a checkpoint store. When unset, Run resolves
// one from the global Redis client (and degrades to a non-resumable run when
// Redis is unavailable).
func WithCheckPointStore(s canvas.CheckPointStore) PipelineOption {
	return func(p *Pipeline) { p.store = s }
}

// WithRunTracker injects a RunTracker for interrupt-id persistence / crash
// recovery. When unset, Run resolves one from the global Redis client.
func WithRunTracker(t *canvas.RunTracker) PipelineOption {
	return func(p *Pipeline) { p.tracker = t }
}

// WithRequireResume disables the checkpoint-free fallback.
func WithRequireResume() PipelineOption {
	return func(p *Pipeline) { p.requireResume = true }
}

// WithDocumentAttempt binds the pipeline's owning document so progress can be
// mirrored back into the document table (document.progress / run /
// progress_msg) — the canonical store the document-list endpoint serves.
// Pass the empty string to disable the mirror (e.g. headless/test runs where
// the document row is not materialized).
func WithDocumentAttempt(docID, attemptID string) PipelineOption {
	return func(p *Pipeline) { p.documentID = docID; p.attemptID = attemptID }
}

// Redelivery of one attempt may resume its checkpoint. An explicit retry of
// the same task must never restore state from a failed or cancelled attempt.
func (p *Pipeline) runID() string {
	if p.attemptID != "" {
		return p.attemptID
	}
	return p.taskID
}

// NewPipelineFromDSL compiles the canonical ingestion canvas DSL.
// It accepts either the inner canvas DSL or the template wrapper whose
// top-level `dsl` field carries that canvas.
func NewPipelineFromDSL(dsl []byte, taskID string, opts ...PipelineOption) (*Pipeline, error) {
	var raw map[string]any
	if err := json.Unmarshal(dsl, &raw); err != nil {
		return nil, fmt.Errorf("pipeline: decode DSL: %w", err)
	}
	canvasDSL, err := unwrapCanvasDSL(raw)
	if err != nil {
		return nil, err
	}
	// Hash the unmodified canvas before DecodeFromDSL or parameter overlays
	// can hide a change to the source definition. Map keys marshal in order.
	definition, err := json.Marshal(canvasDSL)
	if err != nil {
		return nil, fmt.Errorf("pipeline: canonicalize canvas: %w", err)
	}
	cnv, err := canvas.DecodeFromDSL(canvasDSL)
	if err != nil {
		return nil, fmt.Errorf("pipeline: decode canvas DSL: %w", err)
	}
	p := &Pipeline{
		taskID:     taskID,
		canvas:     cnv,
		definition: sha256.Sum256(definition),
	}
	for _, o := range opts {
		o(p)
	}
	return p, nil
}

// DocumentParameters carries a single execution's overrides and the effective
// definition for its operation log. Compile receives the original canvas.
type DocumentParameters struct {
	Overrides   map[string]any
	Snapshot    string
	Spreadsheet map[string]any
}

// ResolveDocumentParameters selects component IDs from a mixed document
// configuration. Global dataset options must never reach the component factory.
func ResolveDocumentParameters(dsl string, config map[string]any, modelID string) (DocumentParameters, error) {
	var raw map[string]any
	if err := json.Unmarshal([]byte(dsl), &raw); err != nil {
		return DocumentParameters{}, fmt.Errorf("decode document pipeline: %w", err)
	}
	graph, err := unwrapCanvasDSL(raw)
	if err != nil {
		return DocumentParameters{}, err
	}
	components, _ := graph["components"].(map[string]any)
	// Documents can outlive the graph they were configured against. Never log
	// user-controlled keys or values, which may include text and credentials.
	unknown := 0
	for id := range config {
		if _, present := components[id]; present {
			continue
		}
		if common.IsDocumentParserSetting(id) {
			continue
		}
		unknown++
	}
	if unknown > 0 {
		common.Warn("Ignoring parser configuration keys absent from the pipeline", zap.Int("count", unknown))
	}
	selected := DocumentParameters{Snapshot: dsl, Overrides: make(map[string]any)}
	sheets := 0
	for id, item := range components {
		node, _ := item.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		params, _ := obj["params"].(map[string]any)
		name, _ := obj["component_name"].(string)
		patch := make(map[string]any)
		if value, present := config[id]; present {
			supplied, ok := value.(map[string]any)
			if !ok || supplied == nil || name == "File" || name == "Begin" {
				return DocumentParameters{}, fmt.Errorf("invalid document parameters for %q", id)
			}
			if _, found := supplied["outputs"]; found {
				return DocumentParameters{}, fmt.Errorf("cannot override outputs of %q", id)
			}
			patch = common.DeepMergeMaps(nil, supplied)
			if name == "Parser" {
				if raw, ok := patch["setups"]; ok {
					legacy, valid := raw.(map[string]any)
					if !valid {
						return DocumentParameters{}, fmt.Errorf("invalid parser setups for %q", id)
					}
					if _, found := legacy["outputs"]; found {
						return DocumentParameters{}, fmt.Errorf("cannot override outputs of %q", id)
					}
					common.FlattenParserSetups(patch)
				}
			}
		}
		if params == nil {
			params = make(map[string]any)
		}
		maps.Copy(params, patch)
		switch name {
		case "Extractor":
			// Use the resolved component name, not the user-chosen node ID.
			// Inject only the effective Extractor and never forward global settings.
			if common.InjectExtractorEnableMetadata(map[string]any{
				"enable_metadata": config["enable_metadata"], "metadata": config["metadata"],
				"built_in_metadata": config["built_in_metadata"], "Extractor:node": params,
			}) {
				patch["enable_metadata"] = params["enable_metadata"]
				patch["metadata"] = params["metadata"]
			}
			if saved, _ := params["llm_id"].(string); saved == "" && modelID != "" {
				patch["llm_id"] = modelID
				params["llm_id"] = modelID
			}
		case "Parser":
			direct, _ := params["spreadsheet"].(map[string]any)
			wasStructured := direct["output_format"] == "json"
			if sheet := documentSpreadsheet(params, config, tableChunkerOnly(node, components)); sheet != nil {
				sheets++
				selected.Spreadsheet = sheet
				if !wasStructured || hasTableSelection(config) {
					params["spreadsheet"] = sheet
					patch["spreadsheet"] = sheet
				}
			}
		}
		if len(patch) != 0 {
			selected.Overrides[id] = patch
			obj["params"] = params
		}
	}
	if sheets != 1 {
		selected.Spreadsheet = nil
	}
	if len(selected.Overrides) > 0 {
		encoded, err := json.Marshal(raw)
		if err != nil {
			return DocumentParameters{}, fmt.Errorf("encode document pipeline: %w", err)
		}
		selected.Snapshot = string(encoded)
	}
	return selected, nil
}

func hasTableSelection(config map[string]any) bool {
	for _, key := range []string{"table_column_mode", "table_column_names", "table_column_roles"} {
		if _, ok := config[key]; ok {
			return true
		}
	}
	return false
}

func tableChunkerOnly(node, components map[string]any) bool {
	downstream, _ := node["downstream"].([]any)
	if len(downstream) != 1 {
		return false
	}
	id, ok := downstream[0].(string)
	if !ok {
		return false
	}
	target, _ := components[id].(map[string]any)
	obj, _ := target["obj"].(map[string]any)
	return obj["component_name"] == "TableChunker"
}

func documentSpreadsheet(params, config map[string]any, tableOnly bool) map[string]any {
	sheet, ok := params["spreadsheet"].(map[string]any)
	if !ok {
		setups, _ := params["setups"].(map[string]any)
		sheet, _ = setups["spreadsheet"].(map[string]any)
	}
	method, _ := sheet["parse_method"].(string)
	switch strings.ToLower(strings.TrimSpace(method)) {
	case "tcadp", "tcadp_parser", "tcadp parser":
		return nil
	}
	if sheet == nil {
		return nil
	}
	selected := hasTableSelection(config)
	configured := sheet["column_mode"] == "auto" || sheet["column_mode"] == "manual"
	// Older table graphs used HTML. Preserve the cells and their roles before
	// HTML rendering, but never change the input type of a different consumer.
	if tableOnly && (configured || selected) {
		sheet["output_format"] = "json"
	} else if sheet["output_format"] != "json" || !configured {
		return nil
	}
	if selected {
		// Flat document-level column choices replace the selection as a unit.
		for _, key := range []string{"column_mode", "column_names", "column_roles"} {
			delete(sheet, key)
			if value, present := config["table_"+key]; present {
				sheet[key] = value
			}
		}
		if _, set := sheet["column_mode"]; !set {
			sheet["column_mode"] = "auto"
		}
	}
	return sheet
}

// WithComponentFactory installs an instance-scoped factory override for this
// pipeline. It is used during canvas compilation so one pipeline run can
// construct task-specific component instances without mutating the process-wide
// runtime default factory.
func (p *Pipeline) WithComponentFactory(factory runtime.ComponentFactory) *Pipeline {
	if p != nil {
		p.factory = factory
	}
	return p
}

func unwrapCanvasDSL(raw map[string]any) (map[string]any, error) {
	if len(raw) == 0 {
		return nil, errNilDSL
	}
	if rawDSL, ok := raw["dsl"]; ok {
		canvasDSL, ok := rawDSL.(map[string]any)
		if !ok || len(canvasDSL) == 0 {
			return nil, errNilDSL
		}
		return canvasDSL, nil
	}
	return raw, nil
}

func mergeInto(dst, src map[string]any) map[string]any {
	if src == nil {
		return dst
	}
	if dst == nil {
		dst = make(map[string]any, len(src))
	}
	for k, v := range src {
		dst[k] = v
	}
	return dst
}

func cloneMapOrEmpty(m map[string]any) map[string]any {
	if m == nil {
		return map[string]any{}
	}
	out := make(map[string]any, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}

// defaultCheckpointTTL is the expiry applied to the eino checkpoint payload
// and the RunTracker hash. A finished run's checkpoint is deleted on success;
// the TTL only guards against leaks from crashed runs that never clean up.
var defaultCheckpointTTL = 24 * time.Hour

// Store the scope and the opaque Eino bytes together. A single Set binds the
// checkpoint, original DSL and overrides to the same write and expiry.
type scopedCheckpoint struct {
	canvas.CheckPointStore
	scope [sha256.Size]byte
}

var errStaleCheckpoint = errors.New("ingestion checkpoint scope changed")

func (s scopedCheckpoint) Get(ctx context.Context, id string) ([]byte, bool, error) {
	data, ok, err := s.CheckPointStore.Get(ctx, id)
	if err != nil || !ok {
		return nil, false, err
	}
	payload, valid := bytes.CutPrefix(data, s.scope[:])
	if !valid || len(payload) == 0 {
		return nil, false, errStaleCheckpoint
	}
	return payload, true, nil
}

func (s scopedCheckpoint) Set(ctx context.Context, id string, payload []byte) error {
	return s.CheckPointStore.Set(ctx, id, append(s.scope[:], payload...))
}

// A checkpoint without its interrupt (or the reverse) is not a recovery
// point. Read failures must leave the previous delivery untouched.
func prepareResume(ctx context.Context, store canvas.CheckPointStore, tracker *canvas.RunTracker, id string) (string, error) {
	_, found, err := store.Get(ctx, id)
	stale := errors.Is(err, errStaleCheckpoint)
	if err != nil && !stale {
		return "", fmt.Errorf("read checkpoint: %w", err)
	}
	var interrupt string
	if tracker != nil {
		interrupt, _, err = tracker.GetInterruptID(ctx, id)
		if err != nil {
			return "", fmt.Errorf("read interrupt: %w", err)
		}
	}
	if !stale && found == (interrupt != "") {
		return interrupt, nil
	}
	if stale || found {
		if err := store.Delete(ctx, id); err != nil {
			return "", fmt.Errorf("delete stale checkpoint: %w", err)
		}
	}
	if interrupt != "" {
		if err := tracker.ClearInterruptID(ctx, id); err != nil {
			return "", fmt.Errorf("clear stale interrupt: %w", err)
		}
	}
	return "", nil
}

// Run executes the ingestion graph, resuming an existing checkpoint if present.
// overrideParams replaces top-level parameters by component ID for this run.
func (p *Pipeline) Run(ctx context.Context, inputs, overrideParams map[string]any) (map[string]any, error) {
	if p == nil {
		return nil, fmt.Errorf("pipeline: Run on nil pipeline")
	}
	if p.canvas == nil {
		return nil, fmt.Errorf("pipeline: canvas is nil")
	}
	if runtime.DefaultFactory() == nil {
		runtime.InstallDefaultRegistryFactory()
	}
	if runtime.DefaultFactory() == nil {
		return nil, fmt.Errorf("pipeline: Run: runtime default component factory is not installed")
	}

	for id, node := range p.canvas.Components {
		name := node.Obj.ComponentName
		_, domain, _, ok := runtime.DefaultRegistry.Lookup(name)
		if name != "Begin" && (!ok || (domain != runtime.CategoryIngestion && domain != runtime.CategoryShared)) {
			return nil, fmt.Errorf("pipeline: component %q is not an ingestion component", id)
		}
	}
	if runtime.ComponentDB(ctx) == nil {
		ctx = runtime.WithComponentDB(ctx, dao.DB)
	}
	ctx = canvas.WithIngestion(ctx)
	compileCtx := ctx
	if p.factory != nil {
		compileCtx = canvas.WithComponentFactory(compileCtx, p.factory)
	}

	store := p.resolveStore()
	tracker := p.resolveTracker()

	if p.requireResume && store == nil {
		return nil, fmt.Errorf("pipeline: Run: %w", ErrResumeUnavailable)
	}
	resumable := store != nil

	var compileOpts []canvas.CompileOption
	if resumable {
		if p.definition == ([sha256.Size]byte{}) {
			return nil, errors.New("pipeline: missing original canvas")
		}
		var override []byte
		if len(overrideParams) > 0 {
			encoded, err := json.Marshal(overrideParams)
			if err != nil {
				return nil, fmt.Errorf("pipeline: canonicalize overrides: %w", err)
			}
			override = encoded
		}
		store = scopedCheckpoint{CheckPointStore: store, scope: sha256.Sum256(append(p.definition[:], override...))}
		compileOpts = append(compileOpts,
			canvas.WithCheckPointStore(store),
			canvas.WithCheckPointID(p.runID()),
			canvas.WithInterruptAfterNonTerminalCpn(),
		)
	}
	if overrideParams != nil {
		compileOpts = append(compileOpts, canvas.WithOverrideParams(overrideParams))
	}
	compiled, err := canvas.Compile(compileCtx, p.canvas, compileOpts...)
	if err != nil {
		return nil, fmt.Errorf("pipeline: Run: compile canvas: %w", err)
	}

	// Record the component count as the authoritative denominator for
	// progress percentage. Best-effort: a DB failure (or headless run
	// with no DB) must not abort the pipeline — progress is observability.
	if p.sink != nil {
		p.sink.OnComponentTotal(ctx, p.taskID, len(p.canvas.Components))
	}
	runState := canvas.NewCanvasState("", p.runID())
	runCtx := canvas.WithState(ctx, runState)

	// Framework-level progress fan-out: the canvas framework
	// (realComponentBody) pulls this callback from ctx via
	// runtime.ProgressCallbackFromContext and records every component
	// start/done/fail event as an ingestion_task_log row. The callback
	// is nil when the DB is not initialized (unit tests, headless
	// runs), in which case TrackProgress is a no-op — progress is an
	// observability concern, not a data dependency.
	runCtx = runtime.WithProgressCallback(runCtx, p.componentProgressCallback(ctx))

	current := cloneMapOrEmpty(inputs)

	// Seed the workflow-wide Globals bag with the run-level metadata
	// (name, tenant_id, kb_id, doc_id, ...) once, from the
	// pipeline run inputs. Downstream components read these from ctx
	// instead of relying on every node re-emitting them. The File
	// component re-publishes `name` (and storage refs) as it derives
	// them mid-run.
	globals.SeedIngestionGlobals(runCtx, current)

	if !resumable {
		return p.runPlain(runCtx, current, compiled, tracker, runState)
	}

	// Resumable path: record the run, then loop Invoke until the graph
	// completes or a non-resumable error surfaces.
	if tracker != nil {
		tenantID, _ := inputs["tenant_id"].(string)
		if err := tracker.Start(ctx, p.runID(), "", tenantID, ""); err != nil {
			common.Error(fmt.Sprintf("pipeline: RunTracker.Start for task %s failed: %v", p.taskID, err), err)
		}
	}
	return p.runResumable(ctx, runCtx, current, compiled, store, tracker, runState)
}

// resolveStore returns the injected store, or a Redis-backed one when the
// global Redis client is available. Returns nil (degraded, non-resumable)
// when neither is present.
func (p *Pipeline) resolveStore() canvas.CheckPointStore {
	if p.store != nil {
		return p.store
	}
	if redis2.Get() != nil {
		return canvas.NewRedisCheckPointStore(defaultCheckpointTTL)
	}
	return nil
}

// resolveTracker mirrors resolveStore for the RunTracker.
func (p *Pipeline) resolveTracker() *canvas.RunTracker {
	if p.tracker != nil {
		return p.tracker
	}
	if redis2.Get() != nil {
		return canvas.NewRunTracker(defaultCheckpointTTL)
	}
	return nil
}

// runPlain executes a single Invoke with no checkpoint/resume. Used when no
// checkpoint store is available; progress is still recorded via the sink.
func (p *Pipeline) runPlain(runCtx context.Context, current map[string]any, compiled *canvas.CompiledCanvas, tracker *canvas.RunTracker, runState *canvas.CanvasState) (map[string]any, error) {
	out, err := compiled.Workflow.Invoke(runCtx, current)
	if err != nil {
		if errors.Is(runCtx.Err(), context.Canceled) || errors.Is(runCtx.Err(), context.DeadlineExceeded) {
			if tracker != nil {
				cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(runCtx), 5*time.Second)
				defer cancel()
				utility.BestEffort("record pipeline cancellation", func() error { return tracker.MarkCancelled(cleanupCtx, p.runID()) })
			}
			return current, fmt.Errorf("pipeline: run cancelled: %w", runCtx.Err())
		}
		if tracker != nil {
			utility.BestEffort("record pipeline failure", func() error { return tracker.MarkFailed(runCtx, p.runID(), "pipeline failed") })
		}
		return current, fmt.Errorf("pipeline: run canvas workflow: %w", err)
	}
	if tracker != nil {
		utility.BestEffort("record pipeline success", func() error { return tracker.MarkSucceeded(runCtx, p.runID()) })
	}
	return finalizeResult(current, out, runState), nil
}

// runResumable checkpoints non-terminal nodes and resumes without user input.
func (p *Pipeline) runResumable(ctx context.Context, runCtx context.Context, current map[string]any, compiled *canvas.CompiledCanvas, store canvas.CheckPointStore, tracker *canvas.RunTracker, runState *canvas.CanvasState) (map[string]any, error) {
	cpID := compiled.CheckPointID
	resumeID, err := prepareResume(ctx, store, tracker, cpID)
	if err != nil && ctx.Err() == nil {
		return current, err
	}
	invokeInput := current
	const maxResumeRounds = 1000
	for round := 0; round < maxResumeRounds; round++ {
		if ctx.Err() != nil {
			return current, p.cancelResume(ctx, store, tracker, cpID)
		}
		invokeCtx := runCtx
		if resumeID != "" {
			invokeCtx = compose.ResumeWithData(runCtx, resumeID, nil)
			invokeInput = nil // resume restores the graph input from checkpoint
		}

		out, invokeErr := compiled.Workflow.Invoke(invokeCtx, invokeInput, compose.WithCheckPointID(cpID))
		if invokeErr == nil {
			cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
			defer cancel()
			p.cleanupCheckpoint(cleanupCtx, store, tracker, cpID)
			if tracker != nil {
				utility.BestEffort("record resumed pipeline success", func() error { return tracker.MarkSucceeded(cleanupCtx, cpID) })
			}
			return finalizeResult(current, out, runState), nil
		}

		if ctx.Err() != nil {
			return current, p.cancelResume(ctx, store, tracker, cpID)
		}

		if !canvas.IsInterruptError(invokeErr) {
			if tracker != nil {
				utility.BestEffort("record resumed pipeline failure", func() error { return tracker.MarkFailed(ctx, cpID, "pipeline failed") })
			}
			return current, fmt.Errorf("pipeline: run canvas workflow: %w", invokeErr)
		}

		// Paused at a non-terminal node: persist for crash recovery, then
		// resume on the next loop iteration's TOP.
		ctxs := canvas.ExtractInterruptContexts(invokeErr)
		id := canvas.FirstInterruptID(ctxs)
		if id == "" {
			return current, errors.New("pipeline: empty interrupt id")
		}
		resumeID = id
		if tracker != nil {
			if err := tracker.AttachInterrupt(ctx, cpID, id); err != nil {
				common.Error(fmt.Sprintf("pipeline: AttachInterrupt for task %s failed: %v", p.taskID, err), err)
			}
		}
	}
	return current, fmt.Errorf("pipeline: run exceeded max resume rounds (%d) for task %s", maxResumeRounds, p.taskID)
}

func (p *Pipeline) cancelResume(ctx context.Context, store canvas.CheckPointStore, tracker *canvas.RunTracker, id string) error {
	cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	p.cleanupCheckpoint(cleanupCtx, store, tracker, id)
	if tracker != nil {
		utility.BestEffort("record resumed pipeline cancellation", func() error { return tracker.MarkCancelled(cleanupCtx, id) })
	}
	return fmt.Errorf("pipeline: run cancelled: %w", ctx.Err())
}

// cleanupCheckpoint wipes the eino checkpoint payload and the persisted
// interrupt id.
func (p *Pipeline) cleanupCheckpoint(ctx context.Context, store canvas.CheckPointStore, tracker *canvas.RunTracker, cpID string) {
	if store != nil {
		if err := store.Delete(ctx, cpID); err != nil {
			common.Error(fmt.Sprintf("pipeline: delete checkpoint %s failed: %v", cpID, err), err)
		}
	}
	if tracker != nil {
		utility.BestEffort("clear pipeline interrupt", func() error { return tracker.ClearInterruptID(ctx, cpID) })
	}
}

// finalizeResult merges the graph output into the input map and attaches the
// canvas state snapshot — the shared success payload for both run paths.
func finalizeResult(current, out map[string]any, runState *canvas.CanvasState) map[string]any {
	if out == nil {
		current["state"] = runState.Snapshot()
		return current
	}
	merged := mergeInto(current, out)
	merged["state"] = runState.Snapshot()
	return merged
}

// componentIndexMap builds a deterministic cpnID → 0-based-index map for
// the task's canvas. Map iteration order is non-deterministic in Go, so
// the cpnIDs are sorted to keep the index stable across runs. The index is
// ingestion-proprietary and computed here at the sink,
// never carried on the shared runtime.ProgressEvent.
func (p *Pipeline) componentIndexMap() map[string]int {
	ids := make([]string, 0, len(p.canvas.Components))
	for id := range p.canvas.Components {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	m := make(map[string]int, len(ids))
	for i, id := range ids {
		m[id] = i
	}
	return m
}

// componentProgressCallback translates canvas events for the task owner.
func (p *Pipeline) componentProgressCallback(ctx context.Context) runtime.ProgressCallback {
	if p.sink == nil {
		return nil
	}
	indexMap := p.componentIndexMap()
	return func(ev runtime.ProgressEvent) {
		var msg string
		switch ev.Phase {
		case runtime.PhaseEnter:
			msg = ev.Component + " Started"
		case runtime.PhaseExit:
			msg = ev.Component + " Done"
		case runtime.PhaseError:
			msg = ev.Component + " Error" // Keep provider data out of document responses.
		}
		p.sink.OnComponentProgress(ctx, ProgressEvent{TaskID: p.taskID, DocumentID: p.documentID, ComponentIndex: indexMap[ev.Component], Component: ev.Component, Message: msg, Phase: int(ev.Phase)})
	}
}
