// Package pregel provides the Pregel execution algorithm for graph processing.
package pregel

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"

	"github.com/google/uuid"
	"multirag/internal/harness/graph/channels"
	"multirag/internal/harness/graph/checkpoint"
	"multirag/internal/harness/graph/constants"
	"multirag/internal/harness/graph/errors"
	"multirag/internal/harness/graph/interrupt"
	"multirag/internal/harness/graph/types"
)

// Engine implements the Pregel (bulk-synchronous parallel) execution model
// for StateGraph. It manages channel-based state communication, concurrent
// task execution via AsyncPipeline, streaming event emission, and checkpoint
// persistence.
//
// Create an Engine via NewEngine with option functions:
//
//	engine := NewEngine(graph,
//	    WithCheckpointer(cp),
//	    WithRecursionLimit(50),
//	)
type Engine struct {
	callbacks           *CallbackManager
	tracedCallbacks     bool // TracedEngine reports run boundaries after its forwarding loop
	graph               types.StateGraph
	checkpointer        checkpoint.BaseCheckpointer
	interrupts          map[string]bool
	interruptsAfter     map[string]bool
	recursionLimit      int
	debug               bool
	config              *types.RunnableConfig
	maxConcurrency      int
	retryPolicy         *types.RetryPolicy
	currentCheckpoint   *checkpoint.Checkpoint
	channelVersions     map[string]int
	versionsSeen        map[string]map[string]int
	cache               Cache
	backgroundExec      *BackgroundExecutor
	dagChoices          map[string]map[string]bool
	deferredCheckpoints []deferredCheckpoint // for DurabilityExit mode
}

// deferredCheckpoint stores checkpoint data for deferred saving (DurabilityExit mode)
type deferredCheckpoint struct {
	ThreadID     string
	CheckpointID string
	Step         int
	Checkpoint   map[string]any
}

// NewEngine creates a new Pregel engine bound to a StateGraph.
// Options configure checkpointer, recursion limit, concurrency, retry, cache, etc.
//
// The engine is reusable across multiple Run calls. Each call creates its own
// background executor for isolation.
func NewEngine(g types.StateGraph, opts ...EngineOption) *Engine {
	eng := &Engine{
		graph:           g,
		interrupts:      make(map[string]bool),
		interruptsAfter: make(map[string]bool),
		recursionLimit:  25,
		debug:           false,
		config:          types.NewRunnableConfig(),
		maxConcurrency:  10,
		retryPolicy:     nil,
		channelVersions: make(map[string]int),
		versionsSeen:    make(map[string]map[string]int),
		cache:           &NoopCache{},
	}

	for _, opt := range opts {
		opt(eng)
	}

	// Initialize background executor if not already set
	if eng.backgroundExec == nil {
		eng.backgroundExec = NewBackgroundExecutor(eng.maxConcurrency, 100)
	}

	return eng
}

// EngineOption is an option for configuring the Pregel engine.
// Available options: WithCheckpointer, WithInterrupts, WithRecursionLimit,
// WithDebug, WithConfig, WithMaxConcurrency, WithRetryPolicy, WithCache,
// WithBackgroundExecutor.
type EngineOption func(*Engine)

// WithCheckpointer sets the checkpointer.
func WithCheckpointer(cp checkpoint.BaseCheckpointer) EngineOption {
	return func(e *Engine) {
		e.checkpointer = cp
	}
}

// WithInterrupts sets the interrupt nodes.
func WithInterrupts(nodes ...string) EngineOption {
	return func(e *Engine) {
		for _, node := range nodes {
			e.interrupts[node] = true
		}
	}
}

// WithInterruptsAfter sets the after-execution interrupt nodes.
func WithInterruptsAfter(nodes ...string) EngineOption {
	return func(e *Engine) {
		for _, node := range nodes {
			e.interruptsAfter[node] = true
		}
	}
}

// WithRecursionLimit sets the recursion limit.
func WithRecursionLimit(limit int) EngineOption {
	return func(e *Engine) {
		e.recursionLimit = limit
	}
}

// WithDebug enables debug mode.
func WithDebug(debug bool) EngineOption {
	return func(e *Engine) {
		e.debug = debug
	}
}

// WithConfig sets the runnable config.
func WithConfig(cfg *types.RunnableConfig) EngineOption {
	return func(e *Engine) {
		if cfg != nil {
			e.config = cfg
		}
	}
}

// WithMaxConcurrency sets the maximum concurrency for node execution.
func WithMaxConcurrency(max int) EngineOption {
	return func(e *Engine) {
		if max > 0 {
			e.maxConcurrency = max
		}
	}
}

// WithRetryPolicy sets the retry policy for node execution.
func WithRetryPolicy(policy *types.RetryPolicy) EngineOption {
	return func(e *Engine) {
		e.retryPolicy = policy
	}
}

// WithCache sets the cache for the engine.
func WithCache(cache Cache) EngineOption {
	return func(e *Engine) {
		e.cache = cache
	}
}

// WithBackgroundExecutor sets the background executor for the engine.
func WithBackgroundExecutor(exec *BackgroundExecutor) EngineOption {
	return func(e *Engine) {
		e.backgroundExec = exec
	}
}

// WithCallbacks attaches lifecycle observers to graph executions.
func WithCallbacks(cb *CallbackManager) EngineOption {
	return func(e *Engine) { e.callbacks = cb }
}

// ResumeFork runs against a new checkpoint thread and independent observer,
// preserving graph options and the caller's application configuration.
func (e *Engine) ResumeFork(ctx context.Context, saver checkpoint.BaseCheckpointer, threadID, checkpointID string, callbacks *CallbackManager) (any, error) {
	branch := *e
	branch.config = types.NewRunnableConfig().Merge(e.config).WithThreadID(threadID).WithRunID(threadID)
	branch.config.Set(constants.ConfigKeyThreadID, threadID)
	branch.config.Set(constants.ConfigKeyCheckpointID, checkpointID)
	branch.checkpointer = saver
	branch.callbacks = callbacks
	return branch.RunSync(ctx, nil)
}

// ExecuteResult represents the result of graph execution.
type ExecuteResult struct {
	// Final state of the graph.
	State any
	// Checkpoint ID for this execution.
	CheckpointID string
	// Metadata about the execution.
	Metadata map[string]any
}

// Run executes the graph using the Pregel algorithm and returns streaming events.
// outputCh yields StreamEvent values (checkpoints, task start/end, state updates,
// and a final event with the complete state). errCh receives a single error on failure
// or nil on clean completion.
//
// The caller MUST read from outputCh until it is closed to prevent goroutine leaks.
// For synchronous execution, use RunSync instead.
func (e *Engine) Run(ctx context.Context, input any, mode types.StreamMode) (<-chan any, <-chan error) {
	outputCh := make(chan any, 100)
	errCh := make(chan error, 1)

	// A run owns all execution and checkpoint state. Engines may be reused
	// by concurrent callers with a shared immutable graph and checkpointer.
	run := *e
	e = &run
	e.dagChoices = make(map[string]map[string]bool)
	go func() {
		defer close(errCh)
		threadID := e.getThreadID()
		var exitErr error
		// The error channel belongs to the caller. Reading it back here would
		// race a caller consuming a failure before graph.end is dispatched.
		defer func() {
			if e.callbacks != nil && !e.tracedCallbacks {
				e.callbacks.RunEnd(context.WithoutCancel(ctx), "state_graph", threadID, exitErr)
			}
			if exitErr != nil {
				errCh <- exitErr
			}
		}()
		if e.callbacks != nil && !e.tracedCallbacks {
			e.callbacks.RunStart(ctx, "state_graph", threadID)
		}

		// Create stream manager for event streaming
		streamManager := NewStreamManager(mode, 100)
		ctx, cancel := context.WithCancel(ctx)
		defer cancel()
		streamManager.done = ctx.Done()

		// WaitGroup ensures the forward goroutine exits before we close outputCh,
		// preventing a data race between close(outputCh) and outputCh <- event.
		var fwWg sync.WaitGroup

		// Forward stream events to output channel
		fwWg.Go(func() {
			for event := range streamManager.Events() {
				select {
				case outputCh <- event:
				case <-ctx.Done():
					return
				}
			}
		})

		// Deferred cleanup: close streamManager first (unblocks forward goroutine),
		// then wait for forward goroutine to exit, then close outputCh.
		defer func() {
			streamManager.Close()
			fwWg.Wait()
			close(outputCh)
		}()

		// Create async pipeline for concurrent task execution
		retryPolicy := e.retryPolicy
		if retryPolicy == nil {
			defaultPolicy := types.DefaultRetryPolicy()
			retryPolicy = &defaultPolicy
		}
		asyncPipeline := NewAsyncPipeline(e.maxConcurrency, retryPolicy)
		pipelineCtx := asyncPipeline.Start(ctx)
		defer asyncPipeline.Stop()

		// Reset per-execution engine state.
		// Without this, reusing the same Engine across multiple RunSync calls
		// causes checkpoint maps and channel versions to accumulate indefinitely,
		// leading to unbounded memory growth (soak tests exposed this).
		e.currentCheckpoint = nil
		e.channelVersions = make(map[string]int)
		e.versionsSeen = make(map[string]map[string]int)
		e.deferredCheckpoints = nil

		// Initialize channels
		channelRegistry := channels.NewRegistry()
		graphChannels := e.getGraphChannels()
		for name, ch := range graphChannels {
			channelRegistry.Register(name, ch.Copy())
		}

		// A nil input resumes a saved run without writing replacement state.
		if input != nil {
			if err := e.applyInput(channelRegistry, input); err != nil {
				exitErr = fmt.Errorf("failed to apply input: %w", err)
				return
			}
		}

		pipelineCtx = context.WithValue(pipelineCtx, interrupt.ThreadIDCtxKey{}, threadID)
		if !interrupt.IsInterruptContext(pipelineCtx) {
			pipelineCtx = interrupt.WithInterruptContext(pipelineCtx)
		}
		step := 0
		completedTasks := make(map[string]bool)
		lastCompletedNode := ""
		lastState := input
		skipBefore := false
		var pending []string
		var subStates map[string]json.RawMessage
		if input == nil && e.checkpointer != nil {
			cpConfig := map[string]any{constants.ConfigKeyThreadID: threadID}
			if id, ok := e.config.Get(constants.ConfigKeyCheckpointID); ok {
				cpConfig[constants.ConfigKeyCheckpointID] = id
			}
			data, err := e.checkpointer.Get(ctx, cpConfig)
			if err != nil {
				exitErr = fmt.Errorf("failed to load checkpoint: %w", err)
				return
			}
			if data == nil {
				exitErr = fmt.Errorf("resume checkpoint not found")
				return
			}
			cpData := maps.Clone(data)
			if raw, ok := cpData["__step__"]; ok {
				step, err = strconv.Atoi(fmt.Sprint(raw))
				if err != nil || step < 0 {
					exitErr = fmt.Errorf("invalid checkpoint step")
					return
				}
				lastCompletedNode, ok = cpData["__last_completed_node__"].(string)
				if !ok {
					exitErr = fmt.Errorf("invalid checkpoint last node")
					return
				}
				encoded, ok := cpData["__completed_tasks__"].(string)
				if !ok {
					exitErr = fmt.Errorf("invalid completed tasks")
					return
				}
				if encoded != "" {
					completedTasks = deserializeStringSet(encoded)
				}
				if lastCompletedNode != "" && (!completedTasks[lastCompletedNode] || e.getNode(lastCompletedNode) == nil) {
					exitErr = fmt.Errorf("invalid completed node")
					return
				}
				if names, ok := cpData["__pending__"].(string); ok && names != "" {
					pending = strings.Split(names, "\x00")
					skipBefore = true
				}
				if raw, ok := cpData["__sub_state__"]; ok {
					encoded, ok := raw.(string)
					if !ok || json.Unmarshal([]byte(encoded), &subStates) != nil {
						exitErr = fmt.Errorf("invalid subgraph checkpoint")
						return
					}
				}
				if encoded, ok := cpData["__last_state__"].(string); ok {
					dec := json.NewDecoder(strings.NewReader(encoded))
					dec.UseNumber()
					if err := dec.Decode(&lastState); err != nil {
						exitErr = fmt.Errorf("invalid last state: %w", err)
						return
					}
				}
				for _, k := range []string{"__step__", "__completed_tasks__", "__last_completed_node__", "__last_state__", "__pending__", "__sub_state__"} {
					delete(cpData, k)
				}
			}
			e.registerMapKeys(channelRegistry, cpData)
			if err := channelRegistry.RestoreFromCheckpoint(cpData); err != nil {
				exitErr = fmt.Errorf("failed to restore from checkpoint: %w", err)
				return
			}
			state, err := e.buildOutput(channelRegistry, lastState)
			if err != nil {
				exitErr = err
				return
			}
			lastState = e.mergeStates(lastState, state)
			if e.callbacks != nil {
				id, _ := cpConfig[constants.ConfigKeyCheckpointID].(string)
				e.callbacks.CheckpointLoad(ctx, threadID, id, step)
				e.callbacks.Resume(ctx, threadID)
			}
		}

		// Initialize new checkpoint if none exists
		if e.currentCheckpoint == nil {
			e.currentCheckpoint = checkpoint.NewCheckpoint(threadID, 0)
		}

		// Create per-run background executor (not shared, so concurrent calls are safe)
		backgroundExec := NewBackgroundExecutor(e.maxConcurrency, 100)
		backgroundExec.Start(ctx)
		defer backgroundExec.Stop()
		// Replace engine-level backgroundExec reference for use by async pipeline
		e.backgroundExec = backgroundExec

		// Interrupts are synchronous barriers, including in exit/async mode.
		// Save the remaining tasks so a before-breakpoint need not re-evaluate
		// a branch or replay completed siblings on resume.
		var asyncWrite <-chan error
		waitWrite := func() error {
			if asyncWrite == nil {
				return nil
			}
			err := <-asyncWrite
			asyncWrite = nil
			return err
		}
		defer waitWrite()
		pause := func(nextStep int, names []string, states map[string]json.RawMessage) error {
			if e.checkpointer == nil {
				return nil
			}
			if err := waitWrite(); err != nil {
				return err
			}
			cp := channelRegistry.CreateCheckpoint()
			for _, k := range []string{"__step__", "__completed_tasks__", "__last_completed_node__", "__last_state__", "__pending__", "__sub_state__"} {
				if _, exists := channelRegistry.Get(k); exists {
					return fmt.Errorf("reserved checkpoint key %s", k)
				}
			}
			cp["__step__"] = nextStep
			cp["__completed_tasks__"] = serializeStringSet(completedTasks)
			cp["__last_completed_node__"] = lastCompletedNode
			if len(names) > 0 {
				cp["__pending__"] = strings.Join(names, "\x00")
			}
			if len(states) > 0 {
				b, err := json.Marshal(states)
				if err != nil {
					return err
				}
				cp["__sub_state__"] = string(b)
			}
			if state, ok := lastState.(map[string]any); ok {
				b, err := json.Marshal(state)
				if err != nil {
					return fmt.Errorf("encode last state: %w", err)
				}
				cp["__last_state__"] = string(b)
			}
			return e.saveCheckpoint(ctx, threadID, uuid.NewString(), nextStep, cp)
		}

		for {
			// Check context cancellation at each superstep.
			select {
			case <-ctx.Done():
				exitErr = ctx.Err()
				return
			default:
			}

			// Check recursion limit
			if step >= e.recursionLimit {
				exitErr = &errors.GraphRecursionError{Limit: e.recursionLimit}
				return
			}

			// Emit checkpoint event via stream manager
			streamManager.EmitCheckpoint(step, channelRegistry.CreateCheckpoint())

			// Determine next tasks
			var tasks []*Task
			var err error
			triggers := make(map[string]struct{})
			if len(pending) > 0 {
				for _, name := range pending {
					node := e.getNode(name)
					if node == nil {
						exitErr = &errors.NodeNotFoundError{NodeName: name}
						return
					}
					tasks = append(tasks, e.createTask(node, lastState, e.getTriggers(node), nil))
				}
				pending = nil
			} else {
				tasks, triggers, err = e.prepareNextTasks(ctx, channelRegistry, completedTasks, lastCompletedNode, lastState)
			}
			if err != nil {
				exitErr = fmt.Errorf("failed to prepare next tasks: %w", err)
				return
			}

			// Emit task start events
			if len(tasks) == 0 {
				break
			}

			// Check for interrupts
			interruptedTasks := e.shouldInterrupt(tasks)
			if skipBefore {
				interruptedTasks = nil
				skipBefore = false
			}
			if len(interruptedTasks) > 0 {
				names := make([]string, len(tasks))
				for i, task := range tasks {
					names[i] = task.Name
				}
				if err := pause(step, names, nil); err != nil {
					exitErr = fmt.Errorf("failed to save checkpoint: %w", err)
					return
				}
				interruptNames := make([]string, len(interruptedTasks))
				for i, task := range interruptedTasks {
					interruptNames[i] = task.Name
				}
				streamManager.EmitInterrupt(step, interruptNames)
				if e.callbacks != nil {
					e.callbacks.Interrupt(ctx, interruptNames, step)
				}

				exitErr = &errors.GraphInterrupt{}
				return
			}

			// Execute tasks using async pipeline
			if e.callbacks != nil {
				e.callbacks.StepStart(ctx, step, len(tasks))
			}
			for _, task := range tasks {
				task.subState = subStates[task.Name]
				if e.callbacks != nil {
					e.callbacks.NodeStart(ctx, task.Name, step)
				}
				streamManager.EmitTaskStart(step, task.Name, task.ID)
			}
			subStates = nil
			results, err := e.executeTasksAsync(pipelineCtx, tasks, channelRegistry, asyncPipeline, streamManager, step)
			if e.callbacks != nil {
				stepErr := err
				for _, result := range results {
					e.callbacks.NodeEnd(ctx, result.Name, step, result.Output, result.Err)
					if stepErr == nil {
						stepErr = result.Err
					}
				}
				e.callbacks.StepEnd(ctx, step, stepErr)
			}
			if err != nil {
				exitErr = fmt.Errorf("failed to execute tasks: %w", err)
				return
			}

			// Mark tasks as completed and track last state
			if err := ctx.Err(); err != nil {
				exitErr = err
				return
			}
			var interrupted error
			var interruptTaskNames []string
			states := make(map[string]json.RawMessage)
			for _, result := range results {
				if errors.IsGraphInterrupt(result.Err) {
					interruptTaskNames = append(interruptTaskNames, result.Name)
					if interrupted == nil {
						interrupted = result.Err
					}
					if value, ok := interrupt.GetInterruptValue(result.Err); ok {
						data, err := json.Marshal(value)
						if err != nil {
							exitErr = fmt.Errorf("encode subgraph state: %w", err)
							return
						}
						states[result.Name] = data
					}
					continue
				}
				if result.Err != nil {
					exitErr = fmt.Errorf("node %s failed in step %d: %w", result.Name, step, result.Err)
					return
				}
				completedTasks[result.Name] = true
				lastCompletedNode = result.Name
				lastState = e.mergeStates(lastState, result.Output)
			}

			_, err = e.applyWrites(channelRegistry, results, triggers)
			if err != nil {
				exitErr = fmt.Errorf("failed to apply writes: %w", err)
				return
			}

			values, err := channelRegistry.GetValues()
			if err != nil {
				exitErr = fmt.Errorf("read updated channels: %w", err)
				return
			}
			if e.callbacks != nil && interrupted == nil {
				e.callbacks.stateCommit(ctx, values, step)
			}
			// Conditional edges must see reduced values, not just the last node's delta.
			if _, mapState := lastState.(map[string]any); mapState && len(values) > 0 {
				lastState = e.mergeStates(lastState, values)
			}
			if interrupted != nil {
				if err := pause(step, interruptTaskNames, states); err != nil {
					exitErr = fmt.Errorf("save interrupted tasks: %w", err)
					return
				}
				streamManager.EmitInterrupt(step, interruptTaskNames)
				if e.callbacks != nil {
					e.callbacks.Interrupt(ctx, interruptTaskNames, step)
				}
				exitErr = interrupted
				return
			}
			streamManager.EmitValues(step, values)
			if e.shouldInterruptAfter(results) {
				if err := pause(step+1, nil, nil); err != nil {
					exitErr = fmt.Errorf("save after checkpoint: %w", err)
					return
				}
				streamManager.EmitInterrupt(step, []string{lastCompletedNode})
				if e.callbacks != nil {
					e.callbacks.Interrupt(ctx, []string{lastCompletedNode}, step)
				}
				exitErr = &errors.GraphInterrupt{}
				return
			}

			// Save checkpoint based on durability mode
			if e.checkpointer != nil {
				checkpoint := channelRegistry.CreateCheckpoint()
				checkpointID := uuid.New().String()

				switch e.config.Durability {
				case types.DurabilitySync:
					// Synchronous save - block until complete
					if err := e.saveCheckpoint(ctx, threadID, checkpointID, step, checkpoint); err != nil {
						exitErr = fmt.Errorf("failed to save checkpoint: %w", err)
						return
					}
				case types.DurabilityAsync:
					if err := waitWrite(); err != nil {
						exitErr = err
						return
					}
					done := make(chan error, 1)
					asyncWrite = done
					go func(s int) { done <- e.saveCheckpoint(ctx, threadID, checkpointID, s, checkpoint) }(step)
				case types.DurabilityExit:
					// Defer save until exit - accumulate checkpoints in memory
					// Will be saved in final state
					e.deferCheckpoint(threadID, checkpointID, step, checkpoint)
				default:
					// Default to sync behavior
					if err := e.saveCheckpoint(ctx, threadID, checkpointID, step, checkpoint); err != nil {
						exitErr = fmt.Errorf("failed to save checkpoint: %w", err)
						return
					}
				}
			}

			step++
		}

		// Get final state
		finalState, err := e.buildOutput(channelRegistry, lastState)
		if err != nil {
			exitErr = fmt.Errorf("failed to build output: %w", err)
			return
		}

		// Save deferred checkpoints for DurabilityExit mode
		if e.config.Durability == types.DurabilityExit {
			if err := e.saveDeferredCheckpoints(ctx); err != nil {
				exitErr = fmt.Errorf("failed to save deferred checkpoints: %w", err)
				return
			}
		}

		// Emit final event
		if err := waitWrite(); err != nil {
			exitErr = err
			return
		}
		streamManager.EmitFinal(step, finalState)
	}()

	return outputCh, errCh
}

// prepareNextTasks determines which tasks to execute next.
// This is the standard version that prepares tasks for execution.
func (e *Engine) prepareNextTasks(
	ctx context.Context,
	registry *channels.Registry,
	completedTasks map[string]bool,
	lastCompletedNode string,
	currentState any,
) ([]*Task, map[string]struct{}, error) {
	return e.prepareNextTasksWithMode(ctx, registry, completedTasks, lastCompletedNode, currentState, true)
}

// prepareNextTasksWithMode determines which tasks to execute next with for_execution mode.
// When forExecution is true, tasks are prepared for actual execution.
// When forExecution is false, only task information is prepared (for inspection/planning).
//
// In AllPredecessor (DAG) mode, a node is triggered only when ALL of its incoming edges'
// source nodes have completed. In AnyPredecessor (Pregel/BSP) mode (default), a node is
// triggered when any predecessor completes. AllPredecessor does not support cycles.
func (e *Engine) prepareNextTasksWithMode(
	ctx context.Context,
	registry *channels.Registry,
	completedTasks map[string]bool,
	lastCompletedNode string,
	currentState any,
	forExecution bool,
) ([]*Task, map[string]struct{}, error) {
	tasks := make([]*Task, 0)
	triggerToNodes := make(map[string]struct{})

	// AllPredecessor (DAG) mode: scan all uncompleted nodes and check if
	// ALL of their incoming-edge source nodes have completed.
	if e.graph.GetNodeTriggerMode() == types.NodeTriggerAllPredecessor {
		return e.prepareNextTasksDAG(ctx, completedTasks, currentState, forExecution)
	}

	// If this is the first step
	if len(completedTasks) == 0 {
		entryPoint := e.getEntryPoint()
		if entryPoint == "" {
			return nil, nil, fmt.Errorf("no entry point set")
		}

		// Handle direct edge Start → End (empty/trivial graph)
		if entryPoint == constants.End {
			return tasks, triggerToNodes, nil
		}

		node := e.getNode(entryPoint)
		if node == nil {
			return nil, nil, &errors.NodeNotFoundError{NodeName: entryPoint}
		}

		// Pass node Triggers as task Channels so the first task reads from
		// registered channels rather than receiving a nil state.
		// When the entry point has no explicit triggers, use all registered
		// channel names so it can read the initial input values. This is
		// needed by systems (e.g. canvas) that route data via context
		// rather than channels but still register input channels for
		// the engine's input validation.
		triggers := e.getTriggers(node)
		if len(triggers) == 0 {
			triggers = registry.Names()
		}
		task := e.createTask(node, currentState, triggers, []string{})
		tasks = append(tasks, task)
		triggerToNodes["__start__"] = struct{}{}
		return tasks, triggerToNodes, nil
	}

	// AnyPredecessor (Pregel/BSP) mode: determine next nodes from the
	// last completed node's outgoing edges.
	nextNodes, err := e.getNextNodes(ctx, lastCompletedNode, currentState)
	if err != nil {
		return nil, nil, err
	}

	for _, nodeName := range slices.Sorted(maps.Keys(nextNodes)) {
		node := e.getNode(nodeName)
		if node == nil {
			continue
		}

		// Determine triggers for this node
		triggers := e.getTriggers(node)
		if len(triggers) == 0 {
			triggers = registry.Names()
		}

		// BSP mode: always schedule, even if previously completed (supports loops).
		var task *Task
		if forExecution {
			task = e.createTask(node, currentState, triggers, []string{})
		} else {
			task = e.createTaskInfo(node, currentState, triggers, []string{})
		}
		tasks = append(tasks, task)

		// Build trigger to nodes mapping
		for _, trigger := range triggers {
			triggerToNodes[trigger] = struct{}{}
		}
	}

	return tasks, triggerToNodes, nil
}

// prepareNextTasksDAG prepares tasks in DAG (AllPredecessor) mode.
// It scans all nodes and schedules those whose incoming-edge sources
// have all completed. This is O(n) per call but correct for fan-in patterns.
func (e *Engine) prepareNextTasksDAG(
	ctx context.Context,
	completedTasks map[string]bool,
	currentState any,
	forExecution bool,
) ([]*Task, map[string]struct{}, error) {
	tasks := make([]*Task, 0)
	triggerToNodes := make(map[string]struct{})

	// Build reverse adjacency: for each node, which nodes have edges TO it.
	incomingEdges := e.buildIncomingEdges()
	// Keep all possible predecessors until a branch is decided. Afterwards,
	// a join waits only for paths still reachable from the entry point.
	var reachable map[string]bool
	if conditional := e.graph.GetConditionalEdges(); len(conditional) != 0 {
		outgoing := make(map[string][]string)
		for _, edge := range e.graph.GetEdges() {
			outgoing[edge.From] = append(outgoing[edge.From], edge.To)
		}
		for _, edge := range conditional {
			delete(outgoing, edge.From)
		}
		for _, edge := range conditional {
			if !completedTasks[edge.From] {
				for _, target := range edge.Mapping {
					outgoing[edge.From] = append(outgoing[edge.From], target)
				}
				continue
			}
			choices, ok := e.dagChoices[edge.From]
			if !ok {
				var err error
				choices, err = e.getNextNodes(ctx, edge.From, currentState)
				if err != nil {
					return nil, nil, err
				}
				if forExecution {
					e.dagChoices[edge.From] = choices
				}
			}
			outgoing[edge.From] = slices.Collect(maps.Keys(choices))
		}
		reachable = map[string]bool{}
		incomingEdges = map[string][]string{}
		queue := []string{constants.Start, e.getEntryPoint()}
		for len(queue) > 0 {
			from := queue[0]
			queue = queue[1:]
			if reachable[from] {
				continue
			}
			reachable[from] = true
			for _, to := range outgoing[from] {
				incomingEdges[to] = append(incomingEdges[to], from)
				queue = append(queue, to)
			}
		}
	}

	for _, name := range slices.Sorted(maps.Keys(e.graph.GetNodes())) {
		node := e.getNode(name)
		n := e.getNode(node.Name)
		if n == nil {
			continue
		}
		if completedTasks[node.Name] || (reachable != nil && !reachable[node.Name]) {
			continue
		}

		// Check if all incoming-edge sources have completed.
		predecessors := incomingEdges[node.Name]
		if len(completedTasks) == 0 && node.Name != e.getEntryPoint() && !slices.Contains(predecessors, constants.Start) {
			continue
		}
		allDone := true
		for _, pred := range predecessors {
			// constants.Start and constants.End are always considered completed.
			if pred == constants.Start || pred == constants.End {
				continue
			}
			if !completedTasks[pred] {
				allDone = false
				break
			}
		}
		// Nodes with no incoming edges (beyond start) can run.
		if !allDone {
			continue
		}

		triggers := e.getTriggers(n)
		if len(triggers) == 0 {
			chMap := e.graph.GetChannels()
			triggers = make([]string, 0, len(chMap))
			for name := range chMap {
				triggers = append(triggers, name)
			}
		}
		var task *Task
		if forExecution {
			task = e.createTask(n, currentState, triggers, []string{})
		} else {
			task = e.createTaskInfo(n, currentState, triggers, []string{})
		}
		tasks = append(tasks, task)
		for _, trigger := range triggers {
			triggerToNodes[trigger] = struct{}{}
		}
	}

	// No tasks means all reachable nodes are done.
	return tasks, triggerToNodes, nil
}

// buildIncomingEdges builds a reverse-adjacency map: node → list of nodes with edges TO it.
func (e *Engine) buildIncomingEdges() map[string][]string {
	adj := make(map[string][]string)
	for _, edge := range e.graph.GetEdges() {
		adj[edge.To] = append(adj[edge.To], edge.From)
	}
	return adj
}

// shouldInterrupt checks if graph should be interrupted.
func (e *Engine) shouldInterrupt(tasks []*Task) []*Task {
	var interrupted []*Task
	for _, task := range tasks {
		if e.interrupts[types.All] || e.interrupts[task.Name] {
			interrupted = append(interrupted, task)
		}
	}
	return interrupted
}

// shouldInterruptAfter checks if any SUCCESSFULLY completed task's node name
// is in interruptsAfter. Called AFTER execution and checkpoint save so the
// checkpoint already captures the node's output.
func (e *Engine) shouldInterruptAfter(results []*TaskResult) bool {
	if len(e.interruptsAfter) == 0 {
		return false
	}
	interruptAll := e.interruptsAfter[types.All]
	for _, r := range results {
		if r.Err != nil {
			continue
		}
		if interruptAll || e.interruptsAfter[r.Name] {
			return true
		}
	}
	return false
}

// applyWrites applies task outputs to channels with version management and write merging.
func (e *Engine) applyWrites(
	registry *channels.Registry,
	results []*TaskResult,
	triggerToNodes map[string]struct{},
) (map[string]struct{}, error) {
	updatedChannels := make(map[string]struct{})

	// Sort results for deterministic order
	sort.Slice(results, func(i, j int) bool {
		return results[i].Name < results[j].Name
	})

	// Group writes by channel with write merging
	writesByChannel := make(map[string][]any)
	pendingWrites := make(map[string]*checkpoint.PendingWrite)

	for _, result := range results {
		if result.Err != nil {
			continue
		}
		// Skip nil outputs (node returned nil, nil — no state update)
		if result.Output == nil {
			continue
		}

		// Convert output to map of writes
		outputMap, err := toMap(result.Output)
		if err != nil {
			return nil, fmt.Errorf("failed to convert output to map: %w", err)
		}

		// Apply FieldMapping if the node has field-level routing configured.
		if node := e.getNode(result.Name); node != nil && len(node.FieldMapping) > 0 {
			outputMap = applyFieldMapping(outputMap, node.FieldMapping)
		}

		e.registerMapKeys(registry, outputMap)
		for key, value := range outputMap {
			// Skip nil values
			if value == nil {
				continue
			}

			// Reducer channels need the overwrite marker to bypass aggregation.
			write := value
			// Typed nodes return the entire struct. Only append the new tail
			// when a slice already contains this superstep's input snapshot.
			if e.stateStructType() != nil && reflect.TypeOf(value).Kind() == reflect.Slice {
				ch, _ := registry.Get(key)
				switch ch.(type) {
				case *channels.BinaryOperatorAggregate, *channels.Topic:
					if current, err := ch.Get(); err == nil {
						a, b := reflect.ValueOf(current), reflect.ValueOf(value)
						if a.Kind() == reflect.Slice && a.Len() <= b.Len() {
							same := true
							for i := 0; i < a.Len(); i++ {
								if !reflect.DeepEqual(a.Index(i).Interface(), b.Index(i).Interface()) {
									same = false
									break
								}
							}
							if same {
								write = b.Slice(a.Len(), b.Len()).Interface()
							}
						}
					}
				}
			}
			overwrite := false
			if ow, ok := value.(*types.Overwrite); ok {
				value = ow.Value
				ch, _ := registry.Get(key)
				if _, aggregate := ch.(*channels.BinaryOperatorAggregate); !aggregate {
					write = value
				}
				overwrite = true
			}

			// Add to writes
			writesByChannel[key] = append(writesByChannel[key], write)

			// Track pending write
			pendingWrites[key] = &checkpoint.PendingWrite{
				Channel:   key,
				Value:     value,
				Overwrite: overwrite,
				Node:      result.Name,
			}
		}
	}

	// Apply writes to channels with version management
	for channelName, values := range writesByChannel {
		ch, ok := registry.Get(channelName)
		if !ok {
			// Auto-create a LastValue channel for map-based schemas where no
			// channels were pre-configured (e.g. map[string]any{} schema).
			newCh := channels.NewLastValue(nil)
			registry.Register(channelName, newCh)
			ch = newCh
		}

		// Filter out nil values
		filtered := make([]any, 0, len(values))
		for _, val := range values {
			if val != nil {
				filtered = append(filtered, val)
			}
		}

		// Parallel LastValue writes resolve in task order. Let aggregates and
		// other channels retain their own multi-write semantics.
		if _, ok := ch.(*channels.LastValue); ok && len(filtered) > 1 {
			filtered = filtered[len(filtered)-1:]
		}

		// Update channel
		updated, err := ch.Update(filtered)
		if err != nil {
			return nil, fmt.Errorf("failed to update channel %s: %w", channelName, err)
		}

		if updated && ch.IsAvailable() {
			updatedChannels[channelName] = struct{}{}

			// Increment channel version (engine-level tracking).
			e.channelVersions[channelName]++

			// Also bump the version on the channel itself for ChannelChangedTrigger.
			if vc, ok := ch.(interface{ SetVersion(int) }); ok {
				vc.SetVersion(e.channelVersions[channelName])
			}

			// Update checkpoint if available
			if e.currentCheckpoint != nil {
				e.currentCheckpoint.IncrementChannel(channelName)
			}
		}
	}

	// Store pending writes to checkpoint
	if e.currentCheckpoint != nil {
		for _, pw := range pendingWrites {
			e.currentCheckpoint.AddPendingWrite(pw.Channel, pw.Value, pw.Overwrite, pw.Node)
		}
	}

	// Mark channels as seen by nodes
	for resultName := range writesByChannel {
		if _, ok := triggerToNodes[resultName]; ok {
			for channelName := range updatedChannels {
				e.markSeen(resultName, channelName)
			}
		}
	}

	return updatedChannels, nil
}

// markSeen marks that a node has seen a channel's version.
func (e *Engine) markSeen(node, channel string) {
	if e.versionsSeen[node] == nil {
		e.versionsSeen[node] = make(map[string]int)
	}
	e.versionsSeen[node][channel] = e.channelVersions[channel]

	if e.currentCheckpoint != nil {
		e.currentCheckpoint.MarkSeen(node, channel)
	}
}

// hasSeen checks if a node has seen a channel's current version.
func (e *Engine) hasSeen(node, channel string) bool {
	if versions, ok := e.versionsSeen[node]; ok {
		if version, ok := versions[channel]; ok {
			return version == e.channelVersions[channel]
		}
	}
	return false
}

// executeTasks executes the given tasks concurrently.
func (e *Engine) executeTasks(
	ctx context.Context,
	tasks []*Task,
	registry *channels.Registry,
) ([]*TaskResult, error) {
	results := make([]*TaskResult, len(tasks))
	var wg sync.WaitGroup
	var mu sync.Mutex

	for i, task := range tasks {
		wg.Add(1)
		go func(idx int, t *Task) {
			defer wg.Done()

			result := e.executeTask(ctx, t, registry)

			mu.Lock()
			results[idx] = result
			mu.Unlock()
		}(i, task)
	}

	wg.Wait()

	return results, nil
}

// executeTasksAsync executes tasks using async pipeline with streaming.
func (e *Engine) executeTasksAsync(
	ctx context.Context,
	tasks []*Task,
	registry *channels.Registry,
	asyncPipeline *AsyncPipeline,
	streamManager *StreamManager,
	step int,
) ([]*TaskResult, error) {
	results := make([]*TaskResult, len(tasks))
	var wg sync.WaitGroup
	var mu sync.Mutex

	for i, task := range tasks {
		wg.Add(1)
		go func(idx int, t *Task) {
			defer wg.Done()

			// Read input for this task
			input, err := e.readTaskInput(registry, t)
			if err != nil {
				mu.Lock()
				results[idx] = &TaskResult{
					Name: t.Name,
					Err:  fmt.Errorf("failed to read task input: %w", err),
				}
				mu.Unlock()
				return
			}

			// Define the function to execute
			executeFn := func(ctx context.Context) (any, error) {
				if len(t.subState) > 0 {
					ctx = context.WithValue(ctx, interrupt.SubGraphStateCtxKey, t.subState)
				}
				return t.Func(ctx, input)
			}

			// Use task's retry policy or default
			retryPolicy := e.resolveRetryPolicy(t)
			// Execute with async pipeline
			resultCh := asyncPipeline.ExecuteNode(ctx, t.Name, executeFn, &RetryConfig{Policy: retryPolicy})

			// Wait for result
			select {
			case <-ctx.Done():
				mu.Lock()
				results[idx] = &TaskResult{
					Name: t.Name,
					Err:  ctx.Err(),
				}
				mu.Unlock()
			case asyncResult, ok := <-resultCh:
				if !ok {
					mu.Lock()
					results[idx] = &TaskResult{
						Name: t.Name,
						Err:  fmt.Errorf("async result channel closed unexpectedly"),
					}
					mu.Unlock()
					return
				}

				// Convert async result to task result
				taskResult := &TaskResult{
					Name:   t.Name,
					Output: asyncResult.Output,
					Err:    asyncResult.Err,
				}

				// Emit task end event
				streamManager.EmitTaskEnd(step, t.Name, t.ID, asyncResult.Output, asyncResult.Duration, asyncResult.Err)

				// Emit update event if successful
				if asyncResult.Err == nil {
					streamManager.EmitUpdate(step, t.Name, asyncResult.Output)
				} else {
					// Emit error event
					streamManager.EmitError(step, asyncResult.Err, t.Name)
				}

				mu.Lock()
				results[idx] = taskResult
				mu.Unlock()
			}
		}(i, task)
	}

	wg.Wait()
	return results, nil
}

// executeTask executes a single task with retry logic.
func (e *Engine) executeTask(
	ctx context.Context,
	task *Task,
	registry *channels.Registry,
) *TaskResult {
	// Read input for this task
	input, err := e.readTaskInput(registry, task)
	if err != nil {
		return &TaskResult{
			Name: task.Name,
			Err:  fmt.Errorf("failed to read task input: %w", err),
		}
	}

	// Use RetryExecutor for retry logic
	retryExecutor := NewRetryExecutor(e.resolveRetryPolicy(task))
	// Define the function to execute
	executeFn := func(ctx context.Context) (any, error) {
		return task.Func(ctx, input)
	}

	// Execute with retry
	output, err := retryExecutor.Execute(ctx, task.Name, executeFn)
	if err != nil {
		// Check if it's a retry exhausted error
		if IsRetryExhausted(err) {
			return &TaskResult{
				Name: task.Name,
				Err:  fmt.Errorf("max retries exceeded: %w", err),
			}
		}
		// Check for interrupt
		if errors.IsGraphInterrupt(err) {
			return &TaskResult{
				Name: task.Name,
				Err:  err,
			}
		}
		// Other errors
		return &TaskResult{
			Name: task.Name,
			Err:  err,
		}
	}

	// Success
	return &TaskResult{
		Name:   task.Name,
		Output: output,
		Err:    nil,
	}
}

// readTaskInput reads the input for a task from channels.
func (e *Engine) readTaskInput(registry *channels.Registry, task *Task) (any, error) {
	if len(task.Channels) == 0 {
		values, err := registry.GetValues()
		if err != nil {
			return nil, err
		}
		return e.mapToStateSchema(values)
	}

	// Read values from specified channels
	values := make(map[string]any)
	for _, channelName := range task.Channels {
		if ch, ok := registry.Get(channelName); ok {
			value, err := ch.Get()
			if err != nil {
				if _, isEmpty := err.(*errors.EmptyChannelError); !isEmpty {
					return nil, err
				}
				// Empty channels are OK
				continue
			}
			values[channelName] = value
		}
	}

	return e.mapToStateSchema(values)
}

// stateStructType returns the schema type when graph nodes expect a struct.
func (e *Engine) stateStructType() reflect.Type {
	schema := reflect.TypeOf(e.graph.GetStateSchema())
	if schema != nil && schema.Kind() == reflect.Ptr {
		schema = schema.Elem()
	}
	if schema != nil && schema.Kind() == reflect.Struct {
		return schema
	}
	return nil
}

// mapToStateSchema builds a node's typed state from the registered channels.
func (e *Engine) mapToStateSchema(values map[string]any) (any, error) {
	stateType := e.stateStructType()
	if stateType == nil {
		return values, nil
	}
	state := reflect.New(stateType)
	for i := 0; i < stateType.NumField(); i++ {
		field := stateType.Field(i)
		target := state.Elem().Field(i)
		value, exists := values[field.Name]
		if !target.CanSet() || !exists || value == nil {
			continue
		}
		source := reflect.ValueOf(value)
		if source.Type().AssignableTo(target.Type()) {
			// Each branch owns the backing array it may append to.
			if source.Kind() == reflect.Slice && !source.IsNil() {
				cloned := reflect.MakeSlice(source.Type(), source.Len(), source.Len())
				reflect.Copy(cloned, source)
				target.Set(cloned)
			} else {
				target.Set(source)
			}
			continue
		}
		// JetStream restores JSON values. Decode them into the declared field type.
		data, err := json.Marshal(value)
		if err != nil {
			return nil, fmt.Errorf("encode state field %q: %w", field.Name, err)
		}
		if err := json.Unmarshal(data, target.Addr().Interface()); err != nil {
			return nil, fmt.Errorf("decode state field %q: %w", field.Name, err)
		}
	}
	if reflect.TypeOf(e.graph.GetStateSchema()).Kind() == reflect.Ptr {
		return state.Interface(), nil
	}
	return state.Elem().Interface(), nil
}

// Task represents a task to execute.
type Task struct {
	subState    []byte
	ID          string
	Name        string
	Func        types.NodeFunc
	Channels    []string
	Path        []string
	Triggers    map[string]struct{}
	RetryPolicy *types.RetryPolicy
}

// TaskResult represents the result of executing a task.
type TaskResult struct {
	Name   string
	Output any
	Err    error
	Path   []string // Task path for deterministic ordering (like Python's task_path)
}

// TaskPathStr generates a deterministic string representation of the task path.
// This corresponds to Python's task_path_str function in _algo.py
func TaskPathStr(path []string) string {
	if len(path) == 0 {
		return ""
	}
	// Join path components with separator for deterministic ordering
	return strings.Join(path, "/")
}

// ParseTaskPath parses a task path string back into a path array.
func ParseTaskPath(pathStr string) []string {
	if pathStr == "" {
		return []string{}
	}
	return strings.Split(pathStr, "/")
}

// BuildTaskPath builds a task path from components.
// Supports nested paths like Python's tuple-based paths.
func BuildTaskPath(components ...any) []string {
	path := make([]string, 0, len(components))
	for _, comp := range components {
		switch val := comp.(type) {
		case string:
			path = append(path, val)
		case int:
			path = append(path, fmt.Sprintf("%d", val))
		case []string:
			path = append(path, val...)
		default:
			if stringer, ok := val.(fmt.Stringer); ok {
				path = append(path, stringer.String())
			} else {
				path = append(path, fmt.Sprintf("%v", val))
			}
		}
	}
	return path
}

// Helper methods that access the StateGraph
func (e *Engine) getGraphChannels() map[string]channels.Channel {
	raw := e.graph.GetChannels()
	result := make(map[string]channels.Channel, len(raw))
	for k, v := range raw {
		if ch, ok := v.(channels.Channel); ok {
			result[k] = ch
		}
	}
	return result
}

func (e *Engine) getEntryPoint() string {
	return e.graph.GetEntryPoint()
}

func (e *Engine) getNode(name string) *types.Node {
	node, _ := e.graph.GetNode(name)
	return node
}

func (e *Engine) getNextNodes(ctx context.Context, node string, state any) (map[string]bool, error) {
	nextNodes := make(map[string]bool)

	// (1) Check conditional edges.  When a node has conditional edges,
	// ONLY the matched target(s) are scheduled — the regular-edge
	// fallback is skipped entirely so branchable nodes (Switch,
	// Categorize) route exclusively via the _next value.
	hasConditional := false
	for _, condEdge := range e.graph.GetConditionalEdges() {
		if condEdge.From != node {
			continue
		}
		hasConditional = true
		conditionResult, err := condEdge.Condition(ctx, state)
		if err != nil {
			return nil, fmt.Errorf("conditional edge from %s: %w", node, err)
		}
		conditionKey := fmt.Sprintf("%v", conditionResult)
		targetNode, ok := condEdge.Mapping[conditionKey]
		if !ok {
			return nil, fmt.Errorf("unmapped condition %q from %s", conditionKey, node)
		}
		if targetNode == constants.End {
			return nextNodes, nil
		}
		nextNodes[targetNode] = true
	}

	// (2) Regular edges: ONLY when this node has no conditional edges.
	if !hasConditional && len(nextNodes) == 0 {
		for _, edge := range e.graph.GetEdges() {
			if edge.From == node {
				if edge.To == constants.End {
					return nextNodes, nil
				}
				nextNodes[edge.To] = true
			}
		}
	}

	// (3) Resume fallback: when the last completed node has no outgoing
	// edges but the graph state contains _next (persisted from a
	// Switch/Categorize branch), route directly from _next.  This
	// happens on checkpoint resume because the conditional edge is
	// registered on the Switch node, not on __loop_init__.
	if len(nextNodes) == 0 {
		if st, ok := state.(map[string]any); ok {
			if raw, has := st["_next"]; has && raw != nil {
				add := func(name string) {
					if _, ok := e.graph.GetNode(name); ok && name != node {
						nextNodes[name] = true
					}
				}
				switch tv := raw.(type) {
				case string:
					add(tv)
				case []string:
					for _, name := range tv {
						add(name)
					}
				case []any:
					for _, v := range tv {
						if name, ok := v.(string); ok {
							add(name)
						}
					}
				}
			}
		}
	}

	// (4) Branches: always included on top of whatever was scheduled.
	for _, branch := range e.graph.GetBranches() {
		if branch.From == node {
			branchResult, err := branch.Condition(ctx, state)
			if err != nil {
				return nil, fmt.Errorf("branch from %s: %w", node, err)
			}
			targets := branch.Then(branchResult)
			for _, target := range targets {
				if target == constants.End {
					continue
				}
				nextNodes[target] = true
			}
		}
	}

	return nextNodes, nil
}

func (e *Engine) getTriggers(node *types.Node) []string {
	if node == nil {
		return []string{}
	}
	return node.Triggers
}

func (e *Engine) resolveRetryPolicy(task *Task) *types.RetryPolicy {
	if task.RetryPolicy != nil {
		return task.RetryPolicy
	}
	if e.retryPolicy != nil {
		return e.retryPolicy
	}
	defaultPolicy := types.DefaultRetryPolicy()
	return &defaultPolicy
}

func (e *Engine) createTask(node *types.Node, state any, channels []string, triggers []string) *Task {
	task := &Task{
		ID:          uuid.New().String(),
		Name:        node.Name,
		RetryPolicy: node.RetryPolicy,
		Channels:    channels,
		Triggers:    make(map[string]struct{}),
	}
	if node.Function != nil {
		task.Func = node.Function
	}
	for _, trigger := range triggers {
		task.Triggers[trigger] = struct{}{}
	}
	return task
}

// createTaskInfo creates a task info object for inspection/planning (for_execution=false mode).
// This is similar to Python's prepare_next_tasks with for_execution=False.
func (e *Engine) createTaskInfo(node *types.Node, state any, channels []string, triggers []string) *Task {
	task := &Task{
		ID:          uuid.New().String(),
		Name:        node.Name,
		RetryPolicy: node.RetryPolicy,
		Channels:    channels,
		Triggers:    make(map[string]struct{}),
		Func:        nil,
	}
	for _, trigger := range triggers {
		task.Triggers[trigger] = struct{}{}
	}
	return task
}

// PrepareNextTasksForInspection prepares tasks for inspection/planning only (for_execution=false).
// This corresponds to Python's prepare_next_tasks with for_execution=False.
func (e *Engine) PrepareNextTasksForInspection(
	ctx context.Context,
	registry *channels.Registry,
	completedTasks map[string]bool,
	lastCompletedNode string,
	currentState any,
) ([]*Task, map[string]struct{}, error) {
	return e.prepareNextTasksWithMode(ctx, registry, completedTasks, lastCompletedNode, currentState, false)
}

// An empty map schema is open. Keep inferred keys local to this invocation
// so concurrent threads never see one another's dynamic fields.
func (e *Engine) registerMapKeys(registry *channels.Registry, values map[string]any) {
	if fields, ok := e.graph.GetStateSchema().(map[string]any); ok && len(fields) == 0 {
		for name, value := range values {
			if _, exists := registry.Get(name); !exists {
				registry.Register(name, channels.NewAnyValue(value))
			}
		}
	}
}

func (e *Engine) applyInput(registry *channels.Registry, input any) error {
	inputMap, err := toMap(input)
	if err != nil {
		return err
	}

	// Apply each key to corresponding channel
	writes := make(map[string][]any)
	e.registerMapKeys(registry, inputMap)
	for key, value := range inputMap {
		writes[key] = []any{value}
	}

	if len(writes) > 0 {
		return registry.UpdateChannels(writes)
	}
	return nil
}

func (e *Engine) getThreadID() string {
	if e.config != nil {
		if threadID, ok := e.config.Configurable[constants.ConfigKeyThreadID].(string); ok && threadID != "" {
			return threadID
		}
		if e.config.ThreadID != "" {
			return e.config.ThreadID
		}
	}
	return uuid.New().String()
}

func (e *Engine) buildOutput(registry *channels.Registry, lastState any) (any, error) {
	values, err := registry.GetValues()
	if err != nil {
		return nil, err
	}
	if _, ok := lastState.([]any); ok {
		return lastState, nil
	}
	if len(values) > 0 {
		return e.mapToStateSchema(values)
	}

	return lastState, nil
}

func (e *Engine) mergeStates(existing, next any) any {
	if existing == nil {
		return next
	}

	if next == nil {
		return existing
	}

	// Try to merge maps
	existingMap, ok1 := existing.(map[string]any)
	nextMap, ok2 := next.(map[string]any)

	if ok1 && ok2 {
		result := make(map[string]any)
		for key, val := range existingMap {
			result[key] = val
		}
		for key, val := range nextMap {
			result[key] = val
		}
		return result
	}

	return next
}

// toMap converts a struct or map to a map[string]any.
func toMap(val any) (map[string]any, error) {
	if val == nil {
		return nil, fmt.Errorf("nil value")
	}

	// If it's already a map
	if m, ok := val.(map[string]any); ok {
		return m, nil
	}

	// Use reflection to convert struct to map
	rv := reflect.ValueOf(val)
	if rv.Kind() == reflect.Ptr {
		rv = rv.Elem()
	}

	if rv.Kind() != reflect.Struct && rv.Kind() != reflect.Map {
		return map[string]any{"__root__": val}, nil
	}

	result := make(map[string]any)

	if rv.Kind() == reflect.Map {
		for _, key := range rv.MapKeys() {
			result[fmt.Sprintf("%v", key.Interface())] = rv.MapIndex(key).Interface()
		}
		return result, nil
	}

	// Struct
	rt := rv.Type()
	for i := 0; i < rv.NumField(); i++ {
		field := rt.Field(i)
		// Skip unexported fields
		if field.PkgPath != "" {
			continue
		}
		val := rv.Field(i).Interface()

		// Struct channels are keyed by the declared field name.
		result[field.Name] = val
	}

	return result, nil
}

// saveCheckpoint saves a checkpoint to the checkpointer.
func (e *Engine) saveCheckpoint(ctx context.Context, threadID, checkpointID string, step int, checkpoint map[string]any) error {
	if e.checkpointer == nil {
		return nil
	}
	err := e.checkpointer.Put(ctx, map[string]any{
		constants.ConfigKeyThreadID:     threadID,
		constants.ConfigKeyCheckpointID: checkpointID,
		"step":                          step,
	}, checkpoint)
	if err == nil && e.callbacks != nil {
		e.callbacks.CheckpointSave(ctx, threadID, checkpointID, step)
	}
	return err
}

// deferCheckpoint defers a checkpoint save for DurabilityExit mode.
func (e *Engine) deferCheckpoint(threadID, checkpointID string, step int, checkpoint map[string]any) {
	e.deferredCheckpoints = append(e.deferredCheckpoints, deferredCheckpoint{
		ThreadID:     threadID,
		CheckpointID: checkpointID,
		Step:         step,
		Checkpoint:   checkpoint,
	})
}

// saveDeferredCheckpoints saves all deferred checkpoints (called at exit for DurabilityExit mode).
func (e *Engine) saveDeferredCheckpoints(ctx context.Context) error {
	if e.checkpointer == nil || len(e.deferredCheckpoints) == 0 {
		return nil
	}

	var lastErr error
	for _, dc := range e.deferredCheckpoints {
		if err := e.saveCheckpoint(ctx, dc.ThreadID, dc.CheckpointID, dc.Step, dc.Checkpoint); err != nil {
			lastErr = err
			// Continue saving other checkpoints even if one fails
		}
	}

	// Clear deferred checkpoints after attempting to save
	e.deferredCheckpoints = nil
	return lastErr
}

// RunSync executes the graph synchronously and returns the final state.
// This is a convenience wrapper around Run() for callers that want a blocking API.
//
// RunSync first drains all events from outputCh (reading until it is closed),
// then checks errCh for any execution error. This ordering avoids a race
// between the EventTypeFinal arriving on outputCh and errCh being closed
// (the defer calling close(errCh) runs AFTER close(outputCh)).
func (e *Engine) RunSync(ctx context.Context, input any) (any, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	outputCh, errCh := e.Run(ctx, input, types.StreamModeValues)
	var finalState any
	for outputCh != nil || errCh != nil {
		select {
		case result, ok := <-outputCh:
			if !ok {
				outputCh = nil
				continue
			}
			// Extract final state from StreamEvent wrapping.
			if event, ok := result.(*StreamEvent); ok && event.Type == EventTypeFinal {
				if data, ok := event.Data.(map[string]any); ok {
					finalState = data["state"]
				}
			}
		case err, ok := <-errCh:
			if !ok {
				errCh = nil
			} else if err != nil {
				return nil, err
			}
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return finalState, ctx.Err()
}

// applyFieldMapping filters and remaps an output map according to FieldMapping rules.
// If no mappings are specified, the entire output map is passed through unchanged.
// Each mapping specifies a source field path (From) and a target field path (To).
func applyFieldMapping(output map[string]any, mappings []types.FieldMapping) map[string]any {
	if len(mappings) == 0 {
		return output
	}
	result := make(map[string]any, len(mappings))
	for _, mapping := range mappings {
		val := getNestedField(output, mapping.From)
		if val != nil {
			setNestedField(result, mapping.To, val)
		}
	}
	return result
}

// getNestedField retrieves a value from a nested map using a dot-separated path.
func getNestedField(m map[string]any, path string) any {
	if path == "" {
		return m // return entire map
	}
	parts := strings.Split(path, ".")
	var cur any = m
	for _, part := range parts {
		cm, ok := cur.(map[string]any)
		if !ok {
			return nil
		}
		cur = cm[part]
		if cur == nil {
			return nil
		}
	}
	return cur
}

// setNestedField sets a value in a nested map using a dot-separated path.
func setNestedField(m map[string]any, path string, val any) {
	if path == "" {
		for k, v := range val.(map[string]any) {
			m[k] = v
		}
		return
	}
	parts := strings.Split(path, ".")
	for i := 0; i < len(parts)-1; i++ {
		sub, ok := m[parts[i]]
		if !ok {
			sub = make(map[string]any)
			m[parts[i]] = sub
		}
		var ok2 bool
		m, ok2 = sub.(map[string]any)
		if !ok2 {
			nm := make(map[string]any)
			m[parts[i]] = nm
			m = nm
		}
	}
	m[parts[len(parts)-1]] = val
}

// serializeStringSet encodes a map[string]bool to a NUL-separated string
// for storage in the checkpoint payload.
func serializeStringSet(set map[string]bool) string {
	if len(set) == 0 {
		return ""
	}
	keys := make([]string, 0, len(set))
	for key := range set {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	out := make([]byte, 0, 256)
	for i, key := range keys {
		if i > 0 {
			out = append(out, 0)
		}
		out = append(out, key...)
	}
	return string(out)
}

// deserializeStringSet decodes a NUL-separated string back to a
// map[string]bool.
func deserializeStringSet(encoded string) map[string]bool {
	if encoded == "" {
		return nil
	}
	parts := strings.Split(encoded, "\x00")
	out := make(map[string]bool, len(parts))
	for _, part := range parts {
		out[part] = true
	}
	return out
}
