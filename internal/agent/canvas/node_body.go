// Node bodies use a registered component factory; no placeholder execution path exists.

package canvas

import (
	"context"
	"fmt"
	"maps"
	"strings"

	"github.com/cloudwego/eino/compose"
	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
)

type nodeBodyFn = func(ctx context.Context, in map[string]any) (map[string]any, error)

// ctxKeyOverrideParams carries per-component parameters from Compile to buildNodeBody.
type ctxKeyOverrideParams struct{}

func withOverrideParams(ctx context.Context, m map[string]any) context.Context {
	if m == nil {
		return ctx
	}
	return context.WithValue(ctx, ctxKeyOverrideParams{}, m)
}

func overrideParamsFromContext(ctx context.Context) map[string]any {
	m, _ := ctx.Value(ctxKeyOverrideParams{}).(map[string]any)
	return m
}

// applyOverrideParams replaces whole top-level values without changing the
// shared canvas. buildNodeBody isolates nested values before calling the factory.
func applyOverrideParams(params, cpnOverride map[string]any) map[string]any {
	if len(cpnOverride) == 0 {
		return params
	}
	out := make(map[string]any, len(params)+len(cpnOverride))
	maps.Copy(out, params)
	maps.Copy(out, cpnOverride)
	return out
}

func buildNodeBody(ctx context.Context, cpnID, name string, params map[string]any) (nodeBodyFn, error) {
	switch strings.ToLower(name) {
	case "parallel", "loopitem", "iterationitem", "iteration":
		return nil, fmt.Errorf("canvas: component %q (%s): %w", cpnID, name, runtime.ErrNotImplemented)
	}
	// Routes belong to the validated topology, never to run-time input.
	method, _ := params["exception_method"].(string)
	if overrides := overrideParamsFromContext(ctx); len(overrides) > 0 {
		// overrides is keyed by cpnID; a component only sees its own
		// entry. Components absent from the map are left untouched.
		if cpnOverride, ok := overrides[cpnID].(map[string]any); ok && len(cpnOverride) > 0 {
			params = applyOverrideParams(params, cpnOverride)
		}
	}
	if isLegacyNoOp(name) {
		return nil, fmt.Errorf("canvas: component %q (%s): %w", cpnID, name, runtime.ErrNotImplemented)
	}
	if strings.EqualFold(name, "UserFillUp") {
		return UserFillUpNodeBody(cpnID, params), nil
	}
	factory := componentFactoryFromContext(ctx)
	if factory == nil {
		factory = runtime.DefaultFactory()
	}
	if factory == nil {
		return nil, fmt.Errorf("canvas: no component factory registered for %q (%s)", cpnID, name)
	}
	// A factory may normalize nested values, even on a failed compile. Keep
	// the saved canvas and caller-owned overrides reusable across runs.
	comp, err := factory(name, runtime.CloneComponentParams(params))
	if err != nil {
		return nil, fmt.Errorf("canvas: component %q (%s): factory: %w", cpnID, name, err)
	}
	if comp == nil {
		return nil, fmt.Errorf("canvas: component %q (%s): factory returned nil component", cpnID, name)
	}
	if strings.EqualFold(name, "Agent") {
		fallback, _ := params["exception_default_value"].(string)
		comp = agentWithHandler{Component: comp, method: method, fallback: fallback}
	}
	return realComponentBody(cpnID, name, comp), nil
}

type agentWithHandler struct {
	runtime.Component
	method   string
	fallback string
}

func (a agentWithHandler) Invoke(ctx context.Context, db *gorm.DB, input map[string]any) (map[string]any, error) {
	if a.method == "goto" || a.method == "comment" {
		// Wait for the result before showing a possibly discarded answer.
		ctx = runtime.WithMessageEmitter(ctx, nil)
	}
	result, err := a.Component.Invoke(ctx, db, input)
	if err != nil {
		return nil, err
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if failure, _ := result["_ERROR"].(string); failure != "" {
		switch {
		case a.method == "goto":
			return result, nil
		case a.method == "comment" && a.fallback != "":
			return map[string]any{"content": a.fallback}, nil
		default:
			return nil, fmt.Errorf("agent execution failed")
		}
	}
	return result, nil
}

type ingestionContextKey struct{}

// WithIngestion marks workflows compiled by the ingestion runner. Agent
// canvases share the component registry but may not read ingestion storage.
func WithIngestion(ctx context.Context) context.Context {
	return context.WithValue(ctx, ingestionContextKey{}, true)
}

func realComponentBody(cpnID, componentClass string, comp runtime.Component) nodeBodyFn {
	return func(ctx context.Context, in map[string]any) (map[string]any, error) {
		if _, category, _, ok := runtime.DefaultRegistry.Lookup(componentClass); ok && category == runtime.CategoryIngestion && ctx.Value(ingestionContextKey{}) != true {
			return nil, fmt.Errorf("canvas: component %q requires an ingestion pipeline", cpnID)
		}
		callCtx, cancel := context.WithTimeout(ctx, resolveTimeoutFromContext(ctx, componentClass))
		defer cancel()
		var out map[string]any
		err := runtime.TrackProgress(cpnID, runtime.ProgressCallbackFromContext(ctx), func() error {
			var invokeErr error
			out, invokeErr = comp.Invoke(callCtx, runtime.ComponentDB(callCtx), in)
			if invokeErr != nil {
				return invokeErr
			}
			// ExeSQL and Email expose tool errors as node outputs for single-step inspection.
			// A workflow must still fail before any downstream work runs.
			if componentClass == "ExeSQL" || componentClass == "Email" {
				if msg, _ := out["_ERROR"].(string); msg != "" {
					return fmt.Errorf("%s: %s", componentClass, msg)
				}
			}
			return callCtx.Err()
		})
		if err != nil {
			return nil, fmt.Errorf("canvas: component %q invoke: %w", cpnID, err)
		}
		if out == nil {
			out = make(map[string]any, 1)
		}
		out["__cpn_id__"] = cpnID
		return out, nil
	}
}

// withStateBracket applies the normal state handlers to a Loop child using
// the outer workflow's Eino state. After a resume, the checkpoint and request
// hold distinct state objects, so both must see completed child outputs.
func withStateBracket(body nodeBodyFn) nodeBodyFn {
	return func(ctx context.Context, in map[string]any) (map[string]any, error) {
		if err := compose.ProcessState(ctx, func(ctx context.Context, state *CanvasState) error {
			prepared, err := statePre(ctx, in, state)
			in = prepared
			return err
		}); err != nil {
			return nil, err
		}
		out, err := body(ctx, in)
		if err != nil {
			return nil, err
		}
		err = compose.ProcessState(ctx, func(ctx context.Context, state *CanvasState) error {
			_, err := statePost(ctx, out, state)
			return err
		})
		return out, err
	}
}
