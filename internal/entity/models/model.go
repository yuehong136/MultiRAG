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

package models

import (
	"bytes"
	"encoding/json"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
)

// ReasoningSimple represents simple reasoning capability
type ReasoningSimple struct {
	Type    string `json:"type"`
	Enabled bool   `json:"enabled"`
	Default bool   `json:"default"`
}

// ReasoningBudget represents budget-based reasoning capability
type ReasoningBudget struct {
	Type          string `json:"type"`
	Enabled       bool   `json:"enabled"`
	DefaultTokens int    `json:"default_tokens"`
	TokenRange    struct {
		Min int `json:"min"`
		Max int `json:"max"`
	} `json:"token_range"`
}

// ReasoningEffort represents effort-based reasoning capability
type ReasoningEffort struct {
	Type    string   `json:"type"`
	Enabled bool     `json:"enabled"`
	Default string   `json:"default"`
	Options []string `json:"options"`
}

// Reasoning represents the reasoning capability (can be one of three types)
type Reasoning struct {
	Simple  *ReasoningSimple `json:"-"`
	Budget  *ReasoningBudget `json:"-"`
	Effort  *ReasoningEffort `json:"-"`
	RawType string           `json:"type"`
}

// UnmarshalJSON custom unmarshal for Reasoning
func (r *Reasoning) UnmarshalJSON(data []byte) error {
	var temp map[string]interface{}
	if err := json.Unmarshal(data, &temp); err != nil {
		return err
	}

	typeVal, ok := temp["type"].(string)
	if !ok {
		return fmt.Errorf("reasoning type is required")
	}

	r.RawType = typeVal

	switch typeVal {
	case "simple":
		var simple ReasoningSimple
		dataBytes, _ := json.Marshal(temp)
		if err := json.Unmarshal(dataBytes, &simple); err != nil {
			return err
		}
		r.Simple = &simple
	case "budget":
		var budget ReasoningBudget
		dataBytes, _ := json.Marshal(temp)
		if err := json.Unmarshal(dataBytes, &budget); err != nil {
			return err
		}
		r.Budget = &budget
	case "effort":
		var effort ReasoningEffort
		dataBytes, _ := json.Marshal(temp)
		if err := json.Unmarshal(dataBytes, &effort); err != nil {
			return err
		}
		r.Effort = &effort
	default:
		return fmt.Errorf("unknown reasoning type: %s", typeVal)
	}

	return nil
}

// MarshalJSON custom marshal for Reasoning
func (r *Reasoning) MarshalJSON() ([]byte, error) {
	switch r.RawType {
	case "simple":
		if r.Simple != nil {
			return json.Marshal(r.Simple)
		}
	case "budget":
		if r.Budget != nil {
			return json.Marshal(r.Budget)
		}
	case "effort":
		if r.Effort != nil {
			return json.Marshal(r.Effort)
		}
	}
	return nil, fmt.Errorf("invalid reasoning state")
}

// Multimodal represents multimodal capability
type Multimodal struct {
	Enabled          bool     `json:"enabled"`
	InputModalities  []string `json:"input_modalities,omitempty"`
	OutputModalities []string `json:"output_modalities,omitempty"`
}

// Features represents all features of a model
type Features struct {
	Multimodal *Multimodal `json:"multimodal,omitempty"`
	Reasoning  *Reasoning  `json:"reasoning,omitempty"`
}

// ThinkingClearConfig describes whether reasoning content is cleared by default.
type ThinkingClearConfig struct {
	DefaultValue    bool     `json:"default_value"`
	SupportedModels []string `json:"supported_models"`
}

// ThinkingConfig describes provider-level thinking support.
type ThinkingConfig struct {
	DefaultValue    bool     `json:"default_value"`
	SupportedModels []string `json:"supported_models"`
}

// ProviderFeatures describes capabilities shared by selected provider
type ProviderFeatures struct {
	Thinking      *ThinkingConfig      `json:"thinking,omitempty"`
	ClearThinking *ThinkingClearConfig `json:"clear_thinking,omitempty"`
}

// ModelThinking describes defaults declared by one model. Legacy provider defaults
// remain a fallback for configurations that have not moved to model-level thinking.
type ModelThinking struct {
	DefaultValue  bool `json:"default_value"`
	ClearThinking bool `json:"clear_thinking"`
}

type ModelTools struct {
	Support bool `json:"support"`
}

// Model represents a single LLM model
type Model struct {
	Name              string         `json:"name"`
	Rank              *int           `json:"rank,omitempty"`
	Alias             []string       `json:"alias,omitempty"`
	MaxTokens         int            `json:"max_tokens"`
	MaxOutput         *int           `json:"max_completion_tokens,omitempty"`
	MaxDimension      *int           `json:"max_dimension,omitempty"`
	Dimensions        []int          `json:"dimensions,omitempty"`
	ModelTypes        []string       `json:"model_types"` // Capabilities, such as chat, embedding and rerank.
	Features          Features       `json:"features"`
	Thinking          *ModelThinking `json:"thinking,omitempty"`
	Tools             *ModelTools    `json:"tools,omitempty"`
	Class             *string        `json:"class,omitempty"` // Model family, such as gpt or qwen3.
	ModelTypeMap      map[string]bool
	maxTokensDeclared bool
}

// UnmarshalJSON preserves an explicit zero token limit without changing the
// integer contract used by inference and registration callers.
func (m *Model) UnmarshalJSON(data []byte) error {
	type plain Model
	var decoded plain
	if err := json.Unmarshal(data, &decoded); err != nil {
		return err
	}
	var fields struct {
		MaxTokens *int `json:"max_tokens"`
	}
	if err := json.Unmarshal(data, &fields); err != nil {
		return err
	}
	decoded.maxTokensDeclared = fields.MaxTokens != nil
	*m = Model(decoded)
	return nil
}

// SupportedModel describes a discovered remote ID. Unknown metadata is omitted;
// pointers preserve declared zero values, false thinking defaults and empty types.
type SupportedModel struct {
	Name         string         `json:"name"`
	MaxTokens    *int           `json:"max_tokens,omitempty"`
	MaxOutput    *int           `json:"max_output,omitempty"`
	MaxDimension *int           `json:"max_dimension,omitempty"`
	Dimensions   *[]int         `json:"dimensions,omitempty"`
	ModelTypes   *[]string      `json:"model_types,omitempty"`
	Thinking     *ModelThinking `json:"thinking,omitempty"`
	Tools        *ModelTools    `json:"tools,omitempty"`
}

// DescribeSupportedModels enriches inventory without changing its IDs, order or
// cardinality. It reads this injected catalog and never calls a provider or writes.
func (pm *ProviderManager) DescribeSupportedModels(providerName string, names []string) []SupportedModel {
	result := make([]SupportedModel, 0, len(names))
	for _, name := range names {
		row := SupportedModel{Name: name}
		model, err := pm.GetModelByNameOrAlias(name)
		if err != nil {
			// Provider-specific declarations are useful when the shared catalog has
			// no matching name. Unknown aliases never fall back to another model.
			model, _ = pm.GetModelByName(providerName, name)
			if model != nil {
				model = cloneCatalogModel(model)
			}
		}
		if model != nil {
			if model.maxTokensDeclared || model.MaxTokens != 0 {
				value := model.MaxTokens
				row.MaxTokens = &value
			}
			row.MaxOutput = model.MaxOutput
			row.MaxDimension = model.MaxDimension
			if model.Dimensions != nil {
				row.Dimensions = &model.Dimensions
			}
			if model.ModelTypes != nil {
				row.ModelTypes = &model.ModelTypes
			}
			row.Thinking = model.Thinking
			row.Tools = model.Tools
		}
		// A provider may serve a shorter context or output than the canonical model.
		// Keep other canonical metadata, including embedding dimensions and aliases.
		if preset, err := pm.GetModelByName(providerName, name); err == nil && preset.Name == name {
			if preset.maxTokensDeclared || preset.MaxTokens != 0 {
				window := preset.MaxTokens
				row.MaxTokens = &window
			}
			if preset.MaxOutput != nil {
				output := *preset.MaxOutput
				row.MaxOutput = &output
			}
		}
		result = append(result, row)
	}
	return result
}

// CatalogSummary is the public, read-only limit contract. Registration retains
// its separate max_tokens field for the tenant's configurable context.
func (m *Model) CatalogSummary() map[string]any {
	row := map[string]any{"name": m.Name, "model_types": slices.Clone(m.ModelTypes)}
	if m.maxTokensDeclared || m.MaxTokens != 0 {
		row["context_length"] = m.MaxTokens
	}
	if m.MaxOutput != nil {
		row["max_output"] = *m.MaxOutput
	}
	if m.MaxDimension != nil {
		row["max_dimension"] = *m.MaxDimension
	}
	if m.Dimensions != nil {
		row["dimensions"] = slices.Clone(m.Dimensions)
	}
	if m.Thinking != nil {
		row["thinking"] = "supported"
	}
	if m.Tools != nil && m.Tools.Support {
		row["tools"] = "supported"
	}
	return row
}

// CatalogDetail includes capability settings, without exporting private lookup maps.
func (m *Model) CatalogDetail() map[string]any {
	row := m.CatalogSummary()
	row["features"] = m.Features
	if m.Rank != nil {
		row["rank"] = *m.Rank
	}
	if len(m.Alias) != 0 {
		row["alias"] = slices.Clone(m.Alias)
	}
	if m.Thinking != nil {
		row["thinking"] = *m.Thinking
	}
	if m.Tools != nil {
		row["tools"] = *m.Tools
	}
	if m.Class != nil {
		row["class"] = *m.Class
	}
	return row
}

// UnmarshalJSON validates suffix keys locally while preserving provider extensions.
func (p *Provider) UnmarshalJSON(data []byte) error {
	type plain Provider
	var decoded plain
	if err := json.Unmarshal(data, &decoded); err != nil {
		return err
	}
	var fields struct {
		URLSuffix json.RawMessage `json:"url_suffix"`
	}
	if err := json.Unmarshal(data, &fields); err != nil {
		return err
	}
	if len(fields.URLSuffix) > 0 {
		decoder := json.NewDecoder(bytes.NewReader(fields.URLSuffix))
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(&decoded.URLSuffix); err != nil {
			return fmt.Errorf("url_suffix: %w", err)
		}
	}
	*p = Provider(decoded)
	return nil
}

// Provider represents an LLM provider
type Provider struct {
	Rank        int               `json:"rank"`
	Name        string            `json:"name"`
	Tags        string            `json:"tags"`
	URL         map[string]string `json:"url"`
	URLSuffix   URLSuffix         `json:"url_suffix"`
	Models      []*Model          `json:"models"`
	Features    ProviderFeatures  `json:"features"`
	Class       string            `json:"class,omitempty"` // Default model family for this provider.
	ModelDriver ModelDriver
}

// ProviderManager manages provider and model operations
type ProviderManager struct {
	Providers  []Provider `json:"model_providers"`
	allModels  []*Model
	modelIndex map[string]*Model
}

// ModelResponse represents the standard response structure
type ModelResponse struct {
	Code    int                      `json:"code"`
	Data    []map[string]interface{} `json:"data"`
	Message string                   `json:"message"`
}

// NewProviderManager creates a new ProviderManager by reading all JSON files from a directory
func NewProviderManager(dirPath string) (*ProviderManager, error) {
	providers := []Provider{}

	// Read all files in the directory
	files, err := os.ReadDir(dirPath)
	if err != nil {
		return nil, fmt.Errorf("error reading directory %s: %w", dirPath, err)
	}

	modelFactory := NewModelFactory()

	// Iterate through all files
	for _, file := range files {
		// Skip directories
		if file.IsDir() {
			continue
		}

		// Only process JSON files
		if !strings.HasSuffix(file.Name(), ".json") {
			continue
		}

		// Build full file path
		filePath := filepath.Join(dirPath, file.Name())

		// Read the file
		var data []byte
		data, err = os.ReadFile(filePath)
		if err != nil {
			return nil, fmt.Errorf("error reading file %s: %w", filePath, err)
		}

		// Parse JSON
		var provider Provider
		if err = json.Unmarshal(data, &provider); err != nil {
			return nil, fmt.Errorf("error parsing JSON from file %s: %w", filePath, err)
		}
		if provider.URL["default"] == "" && !strings.EqualFold(provider.Name, "OpenAI-API-Compatible") && !strings.EqualFold(provider.Name, "vllm") && !strings.EqualFold(provider.Name, "ollama") && !strings.EqualFold(provider.Name, "LM-Studio") && !strings.EqualFold(provider.Name, "LocalAI") && !strings.EqualFold(provider.Name, "Xinference") && !strings.EqualFold(provider.Name, "mineru_local") && !strings.EqualFold(provider.Name, "PaddleOCR_Local") && !strings.EqualFold(provider.Name, "GPUStack") && !strings.EqualFold(provider.Name, "Azure-OpenAI") && !strings.EqualFold(provider.Name, "Bedrock") && !strings.EqualFold(provider.Name, "ModelScope") {
			return nil, fmt.Errorf("provider %s has no default URL", provider.Name)
		}

		for _, model := range provider.Models {
			if model.Thinking == nil && provider.Features.Thinking != nil && modelNameHasPrefix(model.Name, provider.Features.Thinking.SupportedModels) {
				model.Thinking = &ModelThinking{
					DefaultValue: provider.Features.Thinking.DefaultValue,
				}
				if provider.Features.ClearThinking != nil && modelNameHasPrefix(model.Name, provider.Features.ClearThinking.SupportedModels) {
					model.Thinking.ClearThinking = provider.Features.ClearThinking.DefaultValue
				}
			}
			modelClass := provider.Class
			if model.Class != nil && *model.Class != "" {
				modelClass = *model.Class
			}
			if modelClass == "" {
				modelClass = ModelClassFromName(model.Name)
			}
			modelClass = strings.ToLower(modelClass)
			model.Class = &modelClass
			model.ModelTypeMap = make(map[string]bool)
			for _, modelType := range model.ModelTypes {
				model.ModelTypeMap[modelType] = true
			}
		}

		provider.ModelDriver, err = modelFactory.CreateModelDriver(provider.Name, provider.URL, provider.URLSuffix)
		if err != nil {
			return nil, fmt.Errorf("error creating model driver for provider %s: %w", provider.Name, err)
		}

		// Add to providers list
		providers = append(providers, provider)
	}

	if len(providers) == 0 {
		return nil, fmt.Errorf("no JSON files found in directory %s", dirPath)
	}

	return &ProviderManager{
		Providers: providers,
	}, nil
}

// 1. List all providers
func (pm *ProviderManager) ListProviders() ([]map[string]interface{}, error) {

	var providers []map[string]interface{}

	for _, provider := range pm.Providers {
		providerData := map[string]interface{}{
			"name":       provider.Name,
			"rank":       provider.Rank,
			"tags":       provider.Tags,
			"url":        provider.URL,
			"url_suffix": provider.URLSuffix,
		}
		providers = append(providers, providerData)
	}

	if len(providers) == 0 {
		return nil, fmt.Errorf("no providers found")
	}

	sort.Slice(providers, func(i, j int) bool {
		a, b := providers[i]["rank"].(int), providers[j]["rank"].(int)
		if a == b {
			return providers[i]["name"].(string) < providers[j]["name"].(string)
		}
		return a > b
	})
	return providers, nil
}

// 2. Show specific provider information (including base_url)
func (pm *ProviderManager) GetProviderByName(providerName string) (map[string]interface{}, error) {

	provider := pm.FindProvider(providerName)
	if provider == nil {
		return nil, fmt.Errorf("provider '%s' not found", providerName)
	}

	providerInfo := map[string]interface{}{
		"name":         provider.Name,
		"tags":         provider.Tags,
		"base_url":     provider.URL,
		"total_models": len(provider.Models),
	}

	return providerInfo, nil
}

// 3. List models under a specific provider
// CatalogRank preserves an explicit zero, including for custom catalogs.
func (model *Model) CatalogRank() int {
	if model == nil || model.Rank == nil {
		return 500
	}
	return *model.Rank
}

func (pm *ProviderManager) ListModels(providerName string) ([]map[string]interface{}, error) {
	provider := pm.FindProvider(providerName)
	if provider == nil {
		return nil, fmt.Errorf("provider '%s' not found", providerName)
	}

	models := []map[string]interface{}{}
	for _, model := range provider.Models {
		modelData := model.CatalogSummary()
		modelData["rank"] = model.CatalogRank()
		modelData["features"] = getFeatureNames(model)
		models = append(models, modelData)
	}

	return models, nil
}

func (pm *ProviderManager) GetModelByName(providerName, modelName string) (*Model, error) {
	provider := pm.FindProvider(providerName)
	if provider == nil {
		return nil, fmt.Errorf("provider '%s' not found", providerName)
	}
	model := pm.FindModel(provider, modelName)
	if model == nil {
		return nil, fmt.Errorf("model '%s' not found", modelName)
	}
	return model, nil
}

func (pm *ProviderManager) GetModelUrl(providerName, modelName, modelType string) (*string, *string, error) {
	provider := pm.FindProvider(providerName)
	if provider == nil {
		return nil, nil, fmt.Errorf("provider '%s' not found", providerName)
	}
	model := pm.FindModel(provider, modelName)
	if model == nil {
		return nil, nil, fmt.Errorf("model '%s' not found", modelName)
	}

	if !model.ModelTypeMap[modelType] {
		return nil, nil, fmt.Errorf("model '%s' does not support model type '%s'", modelName, modelType)
	}
	defaultURL := provider.URL["default"]

	switch modelType {
	case "chat":
		url := fmt.Sprintf("%s%s", defaultURL, provider.URLSuffix.Chat)
		return &url, nil, nil
	case "async_chat":
		chatUrl := fmt.Sprintf("%s%s", defaultURL, provider.URLSuffix.AsyncChat)
		resultUrl := fmt.Sprintf("%s%s", defaultURL, provider.URLSuffix.AsyncResult)
		return &chatUrl, &resultUrl, nil
	case "embedding":
		url := fmt.Sprintf("%s%s", defaultURL, provider.URLSuffix.Embedding)
		return &url, nil, nil
	case "rerank":
		url := fmt.Sprintf("%s%s", defaultURL, provider.URLSuffix.Rerank)
		return &url, nil, nil
	default:
		return nil, nil, fmt.Errorf("model '%s' does not support model type '%s'", modelName, modelType)
	}
}

// 4. Search specific model information with filtering by max_tokens or type
func (pm *ProviderManager) SearchModelInfo(providerName, modelName string, filterBy string, filterValue interface{}) ModelResponse {
	resp := ModelResponse{
		Code:    0,
		Data:    []map[string]interface{}{},
		Message: "success",
	}

	provider := pm.FindProvider(providerName)
	if provider == nil {
		resp.Code = 404
		resp.Message = fmt.Sprintf("Provider '%s' not found", providerName)
		return resp
	}

	model := pm.FindModel(provider, modelName)
	if model == nil {
		resp.Code = 404
		resp.Message = fmt.Sprintf("Model '%s' not found in provider '%s'", modelName, providerName)
		return resp
	}

	// Apply filters
	matchFilter := true
	if filterBy != "" && filterValue != nil {
		switch filterBy {
		case "max_tokens":
			if maxVal, ok := filterValue.(int); ok {
				if model.MaxTokens < maxVal {
					matchFilter = false
					resp.Code = 400
					resp.Message = fmt.Sprintf("Model does not meet filter criteria: max_tokens (%d) < %d",
						model.MaxTokens, maxVal)
				}
			}
		case "type":
			if typeVal, ok := filterValue.(string); ok {
				if !containsModelType(model.ModelTypes, typeVal) {
					matchFilter = false
					resp.Code = 400
					resp.Message = fmt.Sprintf("Model does not meet filter criteria: type '%s' not found", typeVal)
				}
			}
		}
	}

	if matchFilter {
		modelData := map[string]interface{}{
			"name":        model.Name,
			"max_tokens":  model.MaxTokens,
			"model_types": model.ModelTypes,
			"features":    getFeaturesMap(model),
		}

		if filterBy != "" && filterValue != nil {
			modelData["filter_applied"] = map[string]interface{}{
				"field": filterBy,
				"value": filterValue,
			}
		}

		resp.Data = append(resp.Data, modelData)
	}

	return resp
}

// 5. Display models with specific features
func (pm *ProviderManager) SearchByFeature(featureType string) ModelResponse {
	resp := ModelResponse{
		Code:    0,
		Data:    []map[string]interface{}{},
		Message: "success",
	}

	for _, provider := range pm.Providers {
		for _, model := range provider.Models {
			if modelHasFeature(model, featureType) {
				modelData := map[string]interface{}{
					"provider":    provider.Name,
					"name":        model.Name,
					"max_tokens":  model.MaxTokens,
					"model_types": model.ModelTypes,
					"features":    getFeaturesMap(model),
				}
				resp.Data = append(resp.Data, modelData)
			}
		}
	}

	if len(resp.Data) == 0 {
		resp.Code = 404
		resp.Message = fmt.Sprintf("No models found with feature '%s'", featureType)
	}

	return resp
}

// 6. Display models with specific type
func (pm *ProviderManager) SearchByType(modelType string) ModelResponse {
	resp := ModelResponse{
		Code:    0,
		Data:    []map[string]interface{}{},
		Message: "success",
	}

	for _, provider := range pm.Providers {
		for _, model := range provider.Models {
			if containsModelType(model.ModelTypes, modelType) {
				modelData := map[string]interface{}{
					"provider":    provider.Name,
					"name":        model.Name,
					"max_tokens":  model.MaxTokens,
					"model_types": model.ModelTypes,
					"features":    getFeaturesMap(model),
				}
				resp.Data = append(resp.Data, modelData)
			}
		}
	}

	if len(resp.Data) == 0 {
		resp.Code = 404
		resp.Message = fmt.Sprintf("No models found with type '%s'", modelType)
	}

	return resp
}

// Helper: Get features map for response
func getFeatureNames(model *Model) []string {
	featureNames := make([]string, 0, 3)
	if model.Features.Multimodal != nil && model.Features.Multimodal.Enabled {
		featureNames = append(featureNames, "multimodal")
	}
	if model.Features.Reasoning != nil {
		featureNames = append(featureNames, "reasoning")
	}
	if model.Thinking != nil {
		featureNames = append(featureNames, "thinking")
	}
	if model.Tools != nil && model.Tools.Support {
		featureNames = append(featureNames, "tools")
	}
	return featureNames
}

// Helper: Get features map for response
func getFeaturesMap(model *Model) map[string]interface{} {
	featuresMap := make(map[string]interface{})
	features := model.Features

	if features.Multimodal != nil && features.Multimodal.Enabled {
		multimodalMap := map[string]interface{}{
			"enabled":           features.Multimodal.Enabled,
			"input_modalities":  features.Multimodal.InputModalities,
			"output_modalities": features.Multimodal.OutputModalities,
		}
		featuresMap["multimodal"] = multimodalMap
	}

	if features.Reasoning != nil {
		reasoningMap := make(map[string]interface{})
		switch features.Reasoning.RawType {
		case "simple":
			if features.Reasoning.Simple != nil {
				reasoningMap["type"] = "simple"
				reasoningMap["enabled"] = features.Reasoning.Simple.Enabled
				reasoningMap["default"] = features.Reasoning.Simple.Default
			}
		case "budget":
			if features.Reasoning.Budget != nil {
				reasoningMap["type"] = "budget"
				reasoningMap["enabled"] = features.Reasoning.Budget.Enabled
				reasoningMap["default_tokens"] = features.Reasoning.Budget.DefaultTokens
				reasoningMap["token_range"] = map[string]int{
					"min": features.Reasoning.Budget.TokenRange.Min,
					"max": features.Reasoning.Budget.TokenRange.Max,
				}
			}
		case "effort":
			if features.Reasoning.Effort != nil {
				reasoningMap["type"] = "effort"
				reasoningMap["enabled"] = features.Reasoning.Effort.Enabled
				reasoningMap["default"] = features.Reasoning.Effort.Default
				reasoningMap["options"] = features.Reasoning.Effort.Options
			}
		}
		featuresMap["reasoning"] = reasoningMap
	}

	if model.Thinking != nil {
		featuresMap["thinking"] = map[string]interface{}{
			"default_value": model.Thinking.DefaultValue,
			"clear_content": model.Thinking.ClearThinking,
		}
	}

	if model.Tools != nil && model.Tools.Support {
		featuresMap["tools"] = map[string]any{"support": true}
	}
	return featuresMap
}

// Helper: Check if model has a specific feature
func modelHasFeature(model *Model, featureType string) bool {
	features := model.Features
	switch strings.ToLower(featureType) {
	case "multimodal":
		return features.Multimodal != nil && features.Multimodal.Enabled
	case "reasoning":
		return features.Reasoning != nil
	case "reasoning_simple":
		return features.Reasoning != nil && features.Reasoning.RawType == "simple"
	case "reasoning_budget":
		return features.Reasoning != nil && features.Reasoning.RawType == "budget"
	case "reasoning_effort":
		return features.Reasoning != nil && features.Reasoning.RawType == "effort"
	case "tools":
		return model.Tools != nil && model.Tools.Support
	case "thinking":
		return model.Thinking != nil
	default:
		return false
	}
}

func modelNameHasPrefix(modelName string, prefixes []string) bool {
	for _, prefix := range prefixes {
		if strings.HasPrefix(modelName, prefix) {
			return true
		}
	}
	return false
}

// Helper: Find provider by name
func (pm *ProviderManager) FindProvider(name string) *Provider {
	for i := range pm.Providers {
		if strings.EqualFold(pm.Providers[i].Name, name) {
			return &pm.Providers[i]
		}
	}
	return nil
}

// FindModel scopes a catalog lookup to a resolved provider.
func (pm *ProviderManager) FindModel(provider *Provider, modelName string) *Model {
	if provider == nil {
		return nil
	}
	for i := range provider.Models {
		if strings.EqualFold(provider.Models[i].Name, modelName) {
			return provider.Models[i]
		}
	}
	return nil
}

// Helper: Check if model types contains target
func containsModelType(types []string, target string) bool {
	for _, t := range types {
		if strings.EqualFold(t, target) {
			return true
		}
	}
	return false
}

// LoadAllModels replaces the catalog only after complete validation at startup.
// Provider-only fixtures do not depend on a process working directory.
func (pm *ProviderManager) LoadAllModels(path string) error {
	raw, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	var catalog []*Model
	if err := json.Unmarshal(raw, &catalog); err != nil {
		return fmt.Errorf("model catalog: %w", err)
	}
	index := make(map[string]*Model)
	for _, model := range catalog {
		if model == nil || strings.TrimSpace(model.Name) == "" || strings.TrimSpace(model.Name) != model.Name {
			return fmt.Errorf("invalid catalog model name")
		}
		for _, name := range append([]string{model.Name}, model.Alias...) {
			if name == "" || strings.TrimSpace(name) != name {
				return fmt.Errorf("invalid catalog alias")
			}
			// Normalize lookup keys only; catalog names and remote IDs stay intact.
			key := strings.ToLower(name)
			if _, exists := index[key]; exists {
				return fmt.Errorf("duplicate catalog name or alias %q", name)
			}
			index[key] = model
		}
	}
	pm.allModels, pm.modelIndex = catalog, index
	return nil
}

func (pm *ProviderManager) ListAllModels() []*Model {
	result := make([]*Model, len(pm.allModels))
	for i, model := range pm.allModels {
		result[i] = cloneCatalogModel(model)
	}
	return result
}

func (pm *ProviderManager) GetModelByNameOrAlias(name string) (*Model, error) {
	model, ok := pm.modelIndex[strings.ToLower(name)]
	if !ok {
		return nil, fmt.Errorf("model %q not found", name)
	}
	return cloneCatalogModel(model), nil
}

// cloneCatalogModel prevents consumers from changing catalog identity or metadata.
func cloneCatalogModel(model *Model) *Model {
	clone := *model
	if model.MaxOutput != nil {
		value := *model.MaxOutput
		clone.MaxOutput = &value
	}
	if model.Tools != nil {
		v := *model.Tools
		clone.Tools = &v
	}
	if model.MaxDimension != nil {
		v := *model.MaxDimension
		clone.MaxDimension = &v
	}
	clone.Dimensions = slices.Clone(model.Dimensions)
	clone.Alias = slices.Clone(model.Alias)
	clone.ModelTypes = slices.Clone(model.ModelTypes)
	clone.ModelTypeMap = maps.Clone(model.ModelTypeMap)
	if model.Thinking != nil {
		v := *model.Thinking
		clone.Thinking = &v
	}
	if model.Class != nil {
		v := *model.Class
		clone.Class = &v
	}
	if model.Features.Multimodal != nil {
		v := *model.Features.Multimodal
		v.InputModalities = slices.Clone(v.InputModalities)
		v.OutputModalities = slices.Clone(v.OutputModalities)
		clone.Features.Multimodal = &v
	}
	if model.Features.Reasoning != nil {
		v := *model.Features.Reasoning
		if v.Simple != nil {
			p := *v.Simple
			v.Simple = &p
		}
		if v.Budget != nil {
			p := *v.Budget
			v.Budget = &p
		}
		if v.Effort != nil {
			p := *v.Effort
			p.Options = slices.Clone(p.Options)
			v.Effort = &p
		}
		clone.Features.Reasoning = &v
	}
	return &clone
}
