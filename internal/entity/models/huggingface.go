package models

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"unicode"

	"multirag/internal/common"
)

// HuggingFaceModel uses the shared chat transport and the HF inference vector format.
type HuggingFaceModel struct{ *openAIChatDriver }

func NewHuggingFaceModel(baseURL map[string]string, suffix URLSuffix) *HuggingFaceModel {
	// A /v1 endpoint selects the existing hosted router. On a deployment
	// root only chat uses the OpenAI prefix; /info and TEI live alongside it.
	if IsHuggingFaceInferenceRoot(baseURL["default"]) && suffix.Chat == "chat/completions" {
		suffix.Chat = "v1/chat/completions"
	}
	driver := newOpenAIChatDriver(baseURL, suffix, "huggingface", huggingFaceChatBody)
	driver.parser = OpenAIParserConfig
	// The router can coexist with deployment roots in a regional map.
	// A routed /v1 instance must never inherit a local default's policy.
	if len(baseURL) > 0 {
		local := true
		for _, base := range baseURL {
			if !IsHuggingFaceInferenceRoot(base) {
				local = false
				break
			}
		}
		if local {
			driver.httpClient.Transport = localModelTransport()
		}
	}
	return &HuggingFaceModel{driver}
}

func huggingFaceChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if config != nil && config.Thinking != nil {
		mode := "disabled"
		if *config.Thinking {
			mode = "enabled"
		}
		body["thinking"] = map[string]string{"type": mode}
	}
	if stream && config != nil && config.DoSample != nil {
		body["do_sample"] = *config.DoSample
	}
	return body, nil
}

func (h *HuggingFaceModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	if config != nil && config.Dimension < 0 {
		return nil, fmt.Errorf("embedding dimension must be non-negative")
	}
	if len(texts) == 0 {
		return []EmbeddingData{}, nil
	}
	if name == nil || strings.TrimSpace(*name) == "" {
		return nil, fmt.Errorf("huggingface: model name is required")
	}
	// Model IDs may contain an organization separator, but cannot change the URL path.
	parts := strings.Split(*name, "/")
	for _, part := range parts {
		if part == "" || part == "." || part == ".." {
			return nil, fmt.Errorf("huggingface: invalid model ID")
		}
	}
	base, err := resolveModelBaseURL(h.BaseURL, apiRegion(api))
	if err != nil {
		return nil, err
	}
	parsed, err := url.Parse(base)
	if err != nil {
		return nil, err
	}
	// The router's chat API lives under /v1; inference lives beside it.
	parsed.Path = strings.TrimSuffix(strings.TrimRight(parsed.Path, "/"), "/v1")
	privateEmbedding := IsHuggingFaceInferenceRoot(base) && h.URLSuffix.Embedding == "hf-inference/models"
	if privateEmbedding {
		parsed.Path = strings.TrimSuffix(parsed.Path, "/embed")
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	driver := newOpenAIChatDriver(map[string]string{"default": parsed.String()}, h.URLSuffix, h.Name(), huggingFaceChatBody)
	driver.parser = OpenAIParserConfig
	driver.httpClient = h.httpClient
	if h.URLSuffix.Embedding == "" {
		return nil, fmt.Errorf("huggingface: embedding endpoint is not configured")
	}
	for i, part := range parts {
		parts[i] = url.PathEscape(part)
	}
	// Use the already-resolved region while preserving per-call credentials/context.
	resolved := *local
	resolved.Region = nil
	suffix := strings.TrimRight(h.URLSuffix.Embedding, "/") + "/" + strings.Join(parts, "/")
	if privateEmbedding {
		suffix = "embed"
	}
	resp, err := driver.request(http.MethodPost, suffix, &resolved, map[string]interface{}{"inputs": texts})
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var raw [][]*float64
	decoder := json.NewDecoder(resp.Body)
	if err := decoder.Decode(&raw); err != nil {
		return nil, fmt.Errorf("huggingface: decode embeddings: %w", err)
	}
	var trailing any
	if err := decoder.Decode(&trailing); err != io.EOF {
		return nil, fmt.Errorf("huggingface: trailing embedding response")
	}
	vectors := make([][]float64, len(raw))
	for i, row := range raw {
		vectors[i] = make([]float64, len(row))
		for j, value := range row {
			if value == nil {
				return nil, fmt.Errorf("huggingface: null embedding value")
			}
			vectors[i][j] = *value
		}
	}
	if err := ValidateEmbeddings(vectors, len(texts)); err != nil {
		return nil, err
	}
	if config != nil && config.Dimension > 0 {
		for _, vector := range vectors {
			if len(vector) != config.Dimension {
				return nil, fmt.Errorf("embedding dimension does not match request")
			}
		}
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return embeddingData(vectors), nil
}

// IsHuggingFaceInferenceRoot distinguishes a self-hosted TEI/TGI address
// from the existing OpenAI-compatible router and its /v1 proxies.
func IsHuggingFaceInferenceRoot(base string) bool {
	base = strings.TrimRight(strings.TrimSpace(base), "/")
	return base != "" && !strings.HasSuffix(base, "/v1")
}

func huggingFaceCapability(kind any) string {
	switch value := kind.(type) {
	case map[string]any:
		if _, ok := value["embedding"]; ok {
			return "embedding"
		}
		for _, key := range []string{"rerank", "reranker"} {
			if _, ok := value[key]; ok {
				return "rerank"
			}
		}
	case string:
		if strings.Contains(strings.ToLower(value), "embedding") {
			return "embedding"
		}
		if strings.TrimSpace(value) != "" {
			return "chat"
		}
	}
	return ""
}

func (h *HuggingFaceModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	base, err := resolveModelBaseURL(h.BaseURL, apiRegion(api))
	if err != nil {
		return nil, err
	}
	if !IsHuggingFaceInferenceRoot(base) {
		return h.openAIChatDriver.ListModels(ctx, api)
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	// /info may be public. This does not relax the inference credential policy.
	driver := *h.openAIChatDriver
	driver.optionalAPIKey = true
	response, err := driver.request(http.MethodGet, "info", local, nil)
	if err != nil {
		if ctxErr := requestContext(local).Err(); ctxErr != nil {
			return nil, ctxErr
		}
		return nil, fmt.Errorf("huggingface: inference metadata unavailable")
	}
	defer response.Body.Close()
	var info struct {
		ID    string `json:"model_id"`
		Kind  any    `json:"model_type"`
		Input int    `json:"max_input_length"`
		Total int    `json:"max_total_tokens"`
	}
	// Cancellation can interrupt body reads after a successful response header.
	decodeErr := decodeBoundedModelJSON(response.Body, &info)
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	if decodeErr != nil {
		return nil, fmt.Errorf("huggingface: invalid inference metadata")
	}
	kind := huggingFaceCapability(info.Kind)
	limit := info.Input
	if limit == 0 {
		limit = info.Total
	}
	if limit == 0 {
		limit = 8192
	}
	if !validHFModelID(info.ID, local.APIKey) || kind == "" || limit < 0 || limit > 2147483647 {
		return nil, fmt.Errorf("huggingface: invalid inference declaration")
	}
	return []ListModelResponse{{Name: info.ID, ModelTypes: []string{kind}, MaxTokens: &limit}}, nil
}

func validHFModelID(id string, key *string) bool {
	if id == "" || len(id) > 128 || strings.TrimSpace(id) != id || strings.Contains(id, "@") || strings.IndexFunc(id, unicode.IsControl) >= 0 {
		return false
	}
	if key != nil && (id == *key || (len(*key) >= 8 && strings.Contains(id, *key))) {
		return false
	}
	return true
}

func (h *HuggingFaceModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	_, err := h.ListModels(ctx, api)
	return err
}

func (h *HuggingFaceModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, usage *common.ModelUsage) (*RerankResponse, error) {
	startUsage(usage, "rerank")
	base, err := resolveModelBaseURL(h.BaseURL, apiRegion(api))
	if err != nil {
		return nil, err
	}
	if !IsHuggingFaceInferenceRoot(base) {
		return h.DummyModel.Rerank(ctx, name, query, texts, api, config, usage)
	}
	top, err := RerankTopN(len(texts), config)
	if err != nil {
		return nil, err
	}
	if len(texts) == 0 {
		return &RerankResponse{Data: []RerankResult{}}, nil
	}
	if name == nil || strings.TrimSpace(*name) == "" || strings.TrimSpace(query) == "" {
		return nil, fmt.Errorf("huggingface: model and query are required")
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	// As with the Python adapter, accept a fully specified /rerank endpoint.
	driver := *h.openAIChatDriver
	driver.BaseURL = map[string]string{"default": strings.TrimSuffix(base, "/rerank")}
	resolved := *local
	resolved.Region = nil
	response, err := driver.request(http.MethodPost, "rerank", &resolved, map[string]any{"query": query, "texts": texts, "raw_scores": false, "truncate": true})
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	var rows []struct {
		Index *int     `json:"index"`
		Score *float64 `json:"score"`
	}
	decodeErr := decodeBoundedModelJSON(response.Body, &rows)
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	if decodeErr != nil {
		return nil, fmt.Errorf("huggingface: invalid rerank response")
	}
	result := &RerankResponse{Data: make([]RerankResult, len(rows))}
	for i, row := range rows {
		if row.Index == nil || row.Score == nil {
			return nil, fmt.Errorf("huggingface: missing rerank index or score")
		}
		result.Data[i] = RerankResult{Index: *row.Index, RelevanceScore: *row.Score}
	}
	if err := ValidateRerankResponse(result, len(texts), nil); err != nil {
		return nil, err
	}
	sort.SliceStable(result.Data, func(i, j int) bool { return result.Data[i].RelevanceScore > result.Data[j].RelevanceScore })
	result.Data = result.Data[:top]
	return result, nil
}

func apiRegion(api *APIConfig) *string {
	if api == nil {
		return nil
	}
	return api.Region
}

var _ ModelDriver = (*HuggingFaceModel)(nil)
