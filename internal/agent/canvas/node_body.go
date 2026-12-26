// Node bodies use a registered component factory; no placeholder execution path exists.

package canvas

import (
	"context"
	"fmt"
	"strings"

	"github.com/cloudwego/eino/compose"

	"multirag/internal/agent/runtime"
)

type nodeBodyFn = func(ctx context.Context, in map[string]any) (map[string]any, error)

// ctxKeyOverrideParams carries the run-level setups override map into
// BuildWorkflow so a component's `params["setups"]` can be merged with it
// at compile time. The map is keyed by cpnID; each component only sees the
// entry for its own id (an arbitrary string-keyed map). It mirrors the ctx
// plumbing used for the per-run component factory
// (componentFactoryFromContext): the override is threaded through
// canvas.Compile → BuildWorkflow → buildNodeBody without the canvas
// package ever importing the ingestion layer.
type ctxKeyOverrideParams struct{}

// withOverrideParams attaches a run-level setups override map to ctx. It is
// a no-op when m is nil so callers can pass a possibly-nil run parameter
// straight through.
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

// applyOverrideParams returns a clone of params with the per-component
// setups override (already resolved for this cpnID by the caller) merged
// into params["setups"]. The override wins on top-level key collisions. The
// original params map is never mutated — the merge result is a fresh map —
// because the params come from the shared *Canvas and a per-run override
// must not leak into the next Run on the same Pipeline.
func applyOverrideParams(params, cpnOverride map[string]any) map[string]any {
	if len(cpnOverride) == 0 {
		return params
	}
	out := make(map[string]any, len(params)+1)
	for k, v := range params {
		out[k] = v
	}
	base, _ := out["setups"].(map[string]any)
	out["setups"] = mergeSetups(base, cpnOverride)
	return out
}

// mergeSetups merges a component-level setups map (base) with a run-level
// override map. The maps are arbitrary string-keyed maps; when the same
// top-level key exists in both, the override value wins (a full replacement
// of that entry). The merge is shallow: only the top-level key-value pairs
// are considered. (The Parser component happens to use file-type keys such
// as "pdf"/"docx" as one example, but that is not required by this merge.)
func mergeSetups(base, override map[string]any) map[string]any {
	merged := make(map[string]any, len(base)+len(override))
	for k, v := range base {
		merged[k] = v
	}
	for k, ov := range override {
		merged[k] = ov
	}
	return merged
}

func buildNodeBody(ctx context.Context, cpnID, name string, params map[string]any) (nodeBodyFn, error) {
	switch strings.ToLower(name) {
	case "parallel", "loopitem", "iterationitem", "iteration":
		return nil, fmt.Errorf("canvas: component %q (%s): %w", cpnID, name, runtime.ErrNotImplemented)
	}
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
	return realComponentBody(cpnID, name, comp), nil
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
			out, invokeErr = comp.Invoke(callCtx, in)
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
