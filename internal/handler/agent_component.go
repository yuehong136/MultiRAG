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

package handler

import (
	"errors"
	"strings"

	"github.com/gin-gonic/gin"
	"multirag/internal/dao"

	"gorm.io/gorm"
	"multirag/internal/agent/canvas"
	"multirag/internal/agent/component"
	"multirag/internal/agent/dsl"
	"multirag/internal/agent/runtime"
	"multirag/internal/common"
)

// GetComponentInputForm GET /api/v1/agents/:agent_id/components/:component_id/input-form
func (h *AgentHandler) GetComponentInputForm(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	canvasID := c.Param("agent_id")
	componentID := c.Param("component_id")
	if canvasID == "" || componentID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`agent_id` and `component_id` are required.")
		return
	}

	cv, err := h.loader.LoadCanvasByID(c.Request.Context(), user.ID, canvasID)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			common.ResponseWithCodeData(c, common.CodeOperatingError, nil, "Make sure you have permission to access the agent.")
			return
		}
		jsonInternalError(c, err)
		return
	}

	form, err := componentInputForm(cv.DSL, componentID)
	if err != nil {
		mapDSLError(c, componentID, err)
		return
	}
	common.SuccessWithData(c, form, "success")
}

// Static forms override component-generated forms. A malformed form must not
// silently become a different schema through the runtime fallback.
func componentInputForm(raw map[string]any, id string) (map[string]any, error) {
	form, err := dsl.ExtractComponentInputForm(raw, id)
	if !errors.Is(err, dsl.ErrMissingInputForm) {
		return form, err
	}
	name, err := dsl.ExtractComponentName(raw, id)
	if err != nil {
		return nil, err
	}
	params, err := dsl.ExtractComponentParams(raw, id)
	if err != nil {
		return nil, err
	}
	factory := runtime.DefaultFactory()
	if factory == nil {
		return nil, errors.New("component factory not initialised")
	}
	comp, err := factory(name, params)
	if err != nil {
		return nil, dsl.ErrMissingInputForm
	}
	getter, ok := comp.(interface{ GetInputForm() map[string]any })
	if !ok {
		return nil, dsl.ErrMissingInputForm
	}
	form = getter.GetInputForm()
	if form == nil {
		form = map[string]any{}
	}
	return form, nil
}

func componentDebugState(componentID, userID string, inputs map[string]any) *canvas.CanvasState {
	state := canvas.NewCanvasState("debug-"+componentID, "debug-task")
	for key, value := range inputs {
		if field, ok := strings.CutPrefix(key, "sys."); ok {
			if field == "tenant_id" || field == "user_id" {
				// Also protect components reading inputs directly.
				inputs[key] = userID
				continue
			}
			state.SetSys(field, value)
		} else if field, ok := strings.CutPrefix(key, "env."); ok {
			state.SetEnv(field, value)
		} else if node, field, ok := strings.Cut(key, "@"); ok {
			state.SetVar(node, field, value)
		}
	}
	state.SetSys("user_id", userID)
	state.SetSys("tenant_id", userID)
	return state
}

func (h *AgentHandler) DebugComponent(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	canvasID := c.Param("agent_id")
	componentID := c.Param("component_id")
	if canvasID == "" || componentID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`agent_id` and `component_id` are required.")
		return
	}

	var body struct {
		Params map[string]map[string]any `json:"params"`
	}
	if err := c.ShouldBindJSON(&body); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid request: "+err.Error())
		return
	}
	if body.Params == nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`params` is required.")
		return
	}

	cv, err := h.loader.LoadCanvasByID(c.Request.Context(), user.ID, canvasID)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			common.ResponseWithCodeData(c, common.CodeOperatingError, nil, "Make sure you have permission to access the agent.")
			return
		}
		jsonInternalError(c, err)
		return
	}

	name, err := dsl.ExtractComponentName(cv.DSL, componentID)
	if err != nil {
		mapDSLError(c, componentID, err)
		return
	}
	// Debug invokes nodes directly, bypassing canvas.realComponentBody.
	// Ingestion nodes require the document scope bound by the task runner.
	if _, category, _, ok := runtime.DefaultRegistry.Lookup(name); ok && category == runtime.CategoryIngestion {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Component requires an ingestion pipeline.")
		return
	}
	dslParams, err := dsl.ExtractComponentParams(cv.DSL, componentID)
	if err != nil {
		mapDSLError(c, componentID, err)
		return
	}

	inputs := make(map[string]any, len(body.Params))
	for k, v := range body.Params {
		if v == nil {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`params."+k+".value` is required.")
			return
		}
		value, ok := v["value"]
		if !ok {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`params."+k+".value` is required.")
			return
		}
		inputs[k] = value
	}

	factory := runtime.DefaultFactory()
	if factory == nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "component factory not initialised")
		return
	}
	comp, err := factory(name, dslParams)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "component factory: "+err.Error())
		return
	}

	state := componentDebugState(componentID, user.ID, inputs)
	invokeCtx := runtime.WithState(c.Request.Context(), state)
	invokeCtx = component.WithAttachmentOwner(invokeCtx, user.ID)
	if h.agentService != nil {
		invokeCtx = h.agentService.WithAgentModels(invokeCtx, user.ID)
	}

	db := runtime.ComponentDB(invokeCtx)
	if db == nil {
		db = dao.DB
	}
	outputs, err := runtime.TrackElapsed(name, func() (map[string]any, error) { return comp.Invoke(invokeCtx, db, inputs) })
	if err != nil {
		jsonInternalError(c, err)
		return
	}

	common.SuccessWithData(c, outputs, "success")
}

// mapDSLError translates a dsl extractor error into a 102 envelope.
// Centralised so both handlers return consistent error shapes. The
// default arm surfaces unknown errors as 500 (server error) so a
// future unmapped dsl sentinel doesn't silently masquerade as a
// user-data problem (code-review MEDIUM).
func mapDSLError(c *gin.Context, componentID string, err error) {
	switch {
	case errors.Is(err, dsl.ErrComponentNotFound):
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "component not found: "+componentID)
	case errors.Is(err, dsl.ErrMissingInputForm):
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "component has no params.inputs: "+componentID)
	case errors.Is(err, dsl.ErrMalformedDSL):
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "malformed dsl: "+err.Error())
	default:
		jsonInternalError(c, err)
	}
}
