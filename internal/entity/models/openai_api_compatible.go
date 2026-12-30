package models

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"multirag/internal/common"
)

// OpenAIAPICompatibleModel shares the OpenAI wire format with vLLM, but
// deployments supply their own inventory, endpoint and media capabilities.
type OpenAIAPICompatibleModel struct {
	*VLLMModel
	chatDriver    *openAIChatDriver
	embeddingURLs map[string]string
}

var compatibleAPIVersion = regexp.MustCompile(`(?i)/v[0-9]+(?:\.[0-9]+)?(?:alpha|beta)?[0-9]*(?:/|$)`)

// CompatibleAccessToken accepts a raw bearer token or the Web editor's
// credentials envelope. Reject unexpected fields rather than forwarding JSON.
func CompatibleAccessToken(raw string) (string, error) {
	if strings.HasPrefix(raw, "{") || strings.HasPrefix(raw, "[") || strings.HasPrefix(raw, "\"") {
		var fields map[string]any
		if err := decodeStrictModelJSON(strings.NewReader(raw), &fields); err != nil {
			return "", errors.New("invalid compatible credential")
		}
		token, ok := fields["api_key"].(string)
		if !ok {
			return "", errors.New("invalid compatible credential")
		}
		for k, v := range fields {
			if k == "api_key" {
				continue
			}
			if _, valid := v.(bool); k != "is_tools" || !valid {
				return "", errors.New("invalid compatible credential")
			}
		}
		raw = token
	}
	if strings.IndexFunc(raw, func(r rune) bool { return r < 33 || r > 126 }) >= 0 {
		return "", errors.New("invalid compatible credential")
	}
	return raw, nil
}

func NewOpenAIAPICompatibleModel(baseURLs map[string]string, suffix URLSuffix) *OpenAIAPICompatibleModel {
	if suffix.Embedding == "" {
		suffix.Embedding = "embeddings"
	}
	urls := maps.Clone(baseURLs)
	for region, base := range urls {
		parsed, err := url.Parse(strings.TrimSpace(base))
		if err == nil && parsed.Host != "" && !compatibleAPIVersion.MatchString(parsed.Path) {
			urls[region] = strings.TrimRight(strings.TrimSpace(base), "/") + "/v1"
		}
	}
	v := NewVLLMModel(urls, suffix)
	v.httpClient.Transport = hostedModelTransport()
	d := newOpenAIChatDriver(urls, suffix, "OpenAI-API-Compatible", vllmBody)
	d.parser, d.optionalAPIKey, d.httpClient = OpenAIParserConfig, true, v.httpClient
	return &OpenAIAPICompatibleModel{VLLMModel: v, chatDriver: d, embeddingURLs: maps.Clone(baseURLs)}
}

func (m *OpenAIAPICompatibleModel) Name() string { return "OpenAI-API-Compatible" }

func (m *OpenAIAPICompatibleModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, cfg *ChatConfig, usage *common.ModelUsage) (*ChatResponse, error) {
	return m.chatDriver.ChatWithMessages(ctx, name, messages, api, cfg, usage)
}

func (m *OpenAIAPICompatibleModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, cfg *ChatConfig, usage *common.ModelUsage, sender func(*string, *string) error) error {
	return m.chatDriver.ChatStreamlyWithSender(ctx, name, messages, api, cfg, usage, sender)
}

// Embed retains the strict credential and region checks of existing bindings.
func (m *OpenAIAPICompatibleModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, usage *common.ModelUsage) ([]EmbeddingData, error) {
	return embedHTTPWithConfig(m.httpClient, m.embeddingURLs, m.URLSuffix.Embedding, name, texts, api.withContext(ctx), config, embeddingHTTPOptions{usage: usage})
}

// InferCompatibleModelTypes matches the production discovery adapter. A
// modality is a hint about the remote ID, not proof that a driver supports it.
func InferCompatibleModelTypes(name string) []string {
	name = strings.ToLower(name)
	for _, hint := range []struct {
		kind  string
		match []string
	}{
		{"rerank", []string{"rerank"}},
		{"embedding", []string{"embed", "bge"}},
		{"speech2text", []string{"asr", "stt", "transcrib", "whisper"}},
		{"tts", []string{"tts", "text-to-speech"}},
		{"ocr", []string{"ocr"}},
		{"image2text", []string{"vl", "vision", "llava", "minicpm-v", "gpt-4o", "glm-4v", "qvq", "pixtral"}},
	} {
		for _, match := range hint.match {
			if strings.Contains(name, match) {
				if hint.kind == "image2text" {
					return []string{"chat", hint.kind}
				}
				return []string{hint.kind}
			}
		}
	}
	return []string{"chat"}
}

func (m *OpenAIAPICompatibleModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := m.request(http.MethodGet, m.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	return readCompatibleInventory(requestContext(local), resp.Body)
}

func readCompatibleInventory(ctx context.Context, body io.Reader) ([]ListModelResponse, error) {
	return readCompatibleRows(ctx, body, false)
}

// NVIDIA may repeat IDs or return padded placeholders. All other inventories
// require canonical, unique IDs and share the same size and completeness checks.
func readCompatibleRows(ctx context.Context, body io.Reader, normalizeIDs bool) ([]ListModelResponse, error) {
	var result struct {
		Models []struct {
			ID         string `json:"id"`
			MaxTokens  *int   `json:"max_tokens"`
			Completion *int   `json:"max_completion_tokens"`
			Context    *int   `json:"context_length"`
			ModelLen   *int   `json:"max_model_len"`
		} `json:"data"`
		Error    json.RawMessage `json:"error"`
		Total    json.RawMessage `json:"total"`
		More     json.RawMessage `json:"has_more"`
		Next     json.RawMessage `json:"next"`
		NextPage json.RawMessage `json:"next_page"`
	}
	if err := decodeBoundedModelJSON(body, &result); err != nil || modelResponseHasError(result.Error) || result.Models == nil || len(result.Models) > 2000 {
		return nil, errors.New("invalid compatible model inventory")
	}
	if len(result.More) > 0 && string(result.More) != "false" || len(result.Total) > 0 && string(result.Total) != strconv.Itoa(len(result.Models)) {
		return nil, errors.New("incomplete compatible model inventory")
	}
	for _, next := range []json.RawMessage{result.Next, result.NextPage} {
		switch string(next) {
		case "", "null", `""`, "false", "0":
		default:
			return nil, errors.New("incomplete compatible model inventory")
		}
	}
	seen := make(map[string]bool, len(result.Models))
	rows := make([]ListModelResponse, 0, len(result.Models))
	for _, entry := range result.Models {
		name := entry.ID
		if normalizeIDs {
			name = strings.TrimSpace(name)
			if name == "" || seen[name] {
				continue
			}
		}
		if name == "" || strings.TrimSpace(name) != name || utf8.RuneCountInString(name) > 128 || strings.ContainsRune(name, '@') || strings.IndexFunc(name, func(r rune) bool { return !unicode.IsPrint(r) }) >= 0 || seen[name] {
			return nil, errors.New("invalid compatible model ID")
		}
		seen[name] = true
		types := InferCompatibleModelTypes(name)
		// This driver has no OCR transport. Do not offer such IDs as chat models.
		if types[0] == "ocr" {
			continue
		}
		limit := 8192
		for _, value := range []*int{entry.Context, entry.ModelLen, entry.MaxTokens} {
			if value != nil {
				if *value < 0 || *value > 2147483647 {
					return nil, errors.New("invalid compatible context length")
				}
				limit = *value
				break
			}
		}
		output := entry.Completion
		if types[0] != "chat" && types[0] != "image2text" && types[0] != "vision" {
			output = nil
		}
		if output != nil && (*output < 0 || *output > 2147483647) {
			return nil, errors.New("invalid compatible output limit")
		}
		rows = append(rows, ListModelResponse{Name: name, ModelTypes: types, MaxTokens: &limit, MaxOutput: output})
	}
	if normalizeIDs && len(result.Models) > 0 && len(rows) == 0 {
		return nil, errors.New("empty compatible model inventory")
	}
	return rows, ctx.Err()
}

func (m *OpenAIAPICompatibleModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	rows, err := m.ListModels(ctx, api)
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return errors.New("empty compatible model inventory")
	}
	return nil
}

func (m *OpenAIAPICompatibleModel) TranscribeAudio(ctx context.Context, name *string, audio []byte, api *APIConfig, config *ASRConfig, usage *common.ModelUsage) (*ASRResponse, error) {
	return multipartASR(m.httpClient, m.BaseURL, m.URLSuffix.ASR, name, audio, api.withContext(ctx), config, mediaHTTPOptions{optionalAPIKey: true})
}

func compatibleVoice(model string) string {
	lower := strings.ToLower(model)
	if strings.Contains(lower, "cosyvoice") {
		return model + ":anna"
	}
	for _, family := range []string{"fishaudio", "fish-speech", "chattts", "gpt-sovits", "bert-vits2"} {
		if strings.Contains(lower, family) {
			return "alex"
		}
	}
	return "alloy"
}

func (m *OpenAIAPICompatibleModel) AudioSpeech(ctx context.Context, name *string, text string, api *APIConfig, config *TTSConfig, usage *common.ModelUsage) (*TTSResponse, error) {
	body, format, err := speechInput(name, text, config)
	if err != nil {
		return nil, err
	}
	delete(body, "format")
	delete(body, "audio_setting")
	body["model"], body["input"], body["response_format"], body["stream"] = *name, text, format, false
	if config != nil && config.Voice != "" {
		body["voice"] = config.Voice
	} else if _, ok := body["voice"]; !ok {
		body["voice"] = compatibleVoice(*name)
	}
	if v, ok := body["voice"].(string); !ok || strings.TrimSpace(v) == "" {
		return nil, errors.New("voice must be a non-empty string")
	}
	local, cancel := modelLongOpConfig(ctx, api)
	defer cancel()
	resp, err := mediaJSONRequest(m.httpClient, m.BaseURL, m.URLSuffix.TTS, local, body, "", mediaHTTPOptions{optionalAPIKey: true})
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	result, err := readSpeechBytes(resp, format)
	if err != nil {
		return nil, err
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return result, nil
}
