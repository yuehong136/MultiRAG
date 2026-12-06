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

// template_jinja.go — gonja direct import.
package runtime

import (
	"fmt"
	"io"
	"maps"
	"strings"

	"github.com/nikolalohinski/gonja"
	"github.com/nikolalohinski/gonja/config"
)

// ContainsJinjaSyntax reports whether s contains any Jinja2-only
// construct that the regex fast path can't handle:
//
//   - {% ... %}  statements (if, for, set, ...)
//   - {# ... #}  comments
//   - |          filter pipe inside a {{...}} expression
//
// Pure `{{var}}` references (the common v1 case) return false —
// the fast path handles them. The check is a single byte scan, not
// a parse, so the cost is negligible.
func ContainsJinjaSyntax(s string) bool {
	if strings.Contains(s, "{%") {
		return true
	}
	if strings.Contains(s, "{#") {
		return true
	}
	for rest := s; ; {
		_, expr, found := strings.Cut(rest, "{{")
		if !found {
			return false
		}
		body, tail, closed := strings.Cut(expr, "}}")
		if !closed {
			return false
		}
		if strings.ContainsRune(body, '|') {
			return true
		}
		rest = tail
	}
}

// inlineTemplateLoader keeps authored templates within the current DSL.
type inlineTemplateLoader struct{}

func (inlineTemplateLoader) Get(string) (io.Reader, error) {
	return nil, fmt.Errorf("external canvas templates are unavailable")
}

func (inlineTemplateLoader) Path(string) (string, error) {
	return "", fmt.Errorf("external canvas templates are unavailable")
}

// ResolveTemplateJinja renders inline Jinja against an isolated snapshot.
func ResolveTemplateJinja(s string, state *CanvasState) (string, error) {
	if state == nil {
		return "", fmt.Errorf("template: nil canvas state")
	}
	ctx := stateToGonjaContext(state)
	cfg := config.NewConfig()
	cfg.StrictUndefined = true
	tpl, err := gonja.NewEnvironment(cfg, inlineTemplateLoader{}).FromString(s)
	if err != nil {
		return "", fmt.Errorf("template: parse: %w", err)
	}
	out, err := tpl.Execute(ctx)
	if err != nil {
		return "", fmt.Errorf("template: execute: %w", err)
	}
	return out, nil
}

// stateToGonjaContext builds a map[string]any from a CanvasState
// that gonja can resolve. Top-level keys are the cpn ids
// (begin_0, llm_0, ...); values are the per-cpn output buckets
// passed through unchanged so gonja can walk nested structures
// with its native dot syntax ({{ agent_0.user.name }} resolves
// to the bucket's "user" sub-map's "name" key).
func stateToGonjaContext(state *CanvasState) map[string]any {
	outputs := state.Snapshot()
	ctx := make(map[string]any, len(outputs)+3)
	for cpnID, bucket := range outputs {
		ctx[cpnID] = bucket
	}
	state.mu.RLock()
	defer state.mu.RUnlock()
	ctx["sys"] = maps.Clone(state.Sys)
	ctx["env"] = maps.Clone(state.Env)
	ctx["globals"] = maps.Clone(state.Globals)
	return ctx
}

// ResolveTemplateAuto dispatches to the regex fast path
// (ResolveTemplate) or the Jinja2 path (ResolveTemplateJinja)
// based on whether the input contains Jinja2-only syntax. The
// fast path is preferred because:
//
//   - It compiles to a single regex match + state lookup — no
//     parse allocation, no map flatten.
//   - It already handles every `{{ cpn_id@key }}` form that
//     RAGFlow v1 fixtures use (per plan §2.11.6 entry for
//     Switch, Categorize, etc.).
//   - It fails loud on unresolvable refs — useful for catching
//     misconfigured canvases at runtime.
//
// Falls back to gonja only when the input has Jinja2 markers
// ({% %}, {# #}, or | inside a {{...}}). Callers that always
// want Jinja2 semantics can call ResolveTemplateJinja directly.
func ResolveTemplateAuto(s string, state *CanvasState) (string, error) {
	if !ContainsJinjaSyntax(s) {
		return ResolveTemplate(s, state)
	}
	return ResolveTemplateJinja(s, state)
}
