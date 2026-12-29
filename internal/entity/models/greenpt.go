package models

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"

	"multirag/internal/common"
)

const GreenPTProvider = "GreenPT"

type GreenPTModel struct{ *openAIChatDriver }

func NewGreenPTModel(urls map[string]string, suffix URLSuffix) *GreenPTModel {
	// The same saved endpoint is used by chat, vectors, reranking and speech.
	// Keep proxy prefixes when the UI saves a versioned endpoint.
	base := maps.Clone(urls)
	for region, address := range base {
		base[region] = strings.TrimSuffix(strings.TrimRight(address, "/"), "/v1")
	}
	d := newOpenAIChatDriver(base, suffix, GreenPTProvider, greenPTChatBody)
	d.parser = OpenAIParserConfig
	d.httpClient.CheckRedirect = rejectModelRedirect
	d.strictStream, d.waitForStreamEOF, d.rejectNonzeroCode = true, true, true
	d.reasoningAlias, d.terminalWithoutDelta = true, true
	d.streamIdleTimeout = 60 * time.Second
	return &GreenPTModel{d}
}

func greenPTChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	body, err := hostedChatBody(name, messages, config, stream)
	if err == nil && config != nil && config.Thinking != nil {
		mode := "disabled"
		if *config.Thinking {
			mode = "enabled"
		}
		body["thinking"] = map[string]string{"type": mode}
	}
	return body, err
}

func (g *GreenPTModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := g.request(http.MethodGet, g.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	inventory, err := readCompatibleInventory(requestContext(local), resp.Body)
	if err != nil {
		return nil, err
	}
	rows := inventory[:0]
	for _, entry := range inventory {
		switch entry.Name {
		case "green-s", "green-s-pro":
			entry.ModelTypes = []string{"speech2text"}
			*entry.MaxTokens = 0
		case "green-embedding", "qwen3-embedding-8b", "green-rerank":
			*entry.MaxTokens = 32768
		case "glm-5.2", "kimi-k2.7-code":
			entry.Tools = &ModelTools{Support: true}
			*entry.MaxTokens = 262144
			if entry.Name == "glm-5.2" {
				*entry.MaxTokens = 1000000
			}
		default:
			// A compatible ID need not have a working voice, vision or tool API.
			switch entry.ModelTypes[0] {
			case "chat", "embedding", "rerank":
				entry.ModelTypes = entry.ModelTypes[:1]
			default:
				continue
			}
		}
		rows = append(rows, entry)
	}
	return rows, nil
}

func (g *GreenPTModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	rows, err := g.ListModels(ctx, api)
	if err == nil && len(rows) == 0 {
		return errors.New("GreenPT: empty inventory")
	}
	return err
}

func (g *GreenPTModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, usage *common.ModelUsage) ([]EmbeddingData, error) {
	return embedHTTPWithConfig(g.httpClient, g.BaseURL, g.URLSuffix.Embedding, name, texts, api.withContext(ctx), config, embeddingHTTPOptions{usage: usage, parameters: map[string]any{"encoding_format": "float"}, rejectNonzeroCode: true})
}

func (g *GreenPTModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, usage *common.ModelUsage) (*RerankResponse, error) {
	return rerankHTTP(g.httpClient, g.BaseURL, g.URLSuffix.Rerank, name, query, texts, api.withContext(ctx), config, map[string]any{"return_documents": nil}, rerankHTTPOptions{usage: usage})
}

var greenLanguage = regexp.MustCompile(`^[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8}){0,3}$`)

func greenListenOptions(name string, config *ASRConfig) (url.Values, string, error) {
	q := url.Values{"model": {name}}
	media := "application/octet-stream"
	if config == nil {
		return q, media, nil
	}
	if err := ValidateASRConfig(config); err != nil {
		return nil, "", err
	}
	invalid := errors.New("GreenPT: unsupported transcription options")
	if len(config.Language) > 1 || config.Prompt != "" {
		return nil, "", invalid
	}
	if len(config.Language) == 1 {
		q.Set("language", config.Language[0])
	}
	for key, value := range config.Params {
		switch key {
		case "language":
			language, ok := value.(string)
			if !ok || len(config.Language) != 0 {
				return nil, "", invalid
			}
			q.Set(key, language)
		case "detect_language", "punctuate", "smart_format", "diarize", "utterances", "paragraphs":
			enabled, ok := value.(bool)
			if !ok {
				return nil, "", invalid
			}
			q.Set(key, strconv.FormatBool(enabled))
		default:
			return nil, "", invalid
		}
	}
	if q.Has("language") && !greenLanguage.MatchString(q.Get("language")) {
		return nil, "", invalid
	}
	if config.Format != "" {
		media = "audio/" + config.Format
		if config.Format == "mp3" {
			media = "audio/mpeg"
		}
		if config.Format == "m4a" {
			media = "audio/mp4"
		}
	}
	return q, media, nil
}

// TranscribeAudio uses the listen endpoint's raw body and Token authentication.
func (g *GreenPTModel) TranscribeAudio(ctx context.Context, name *string, audio []byte, api *APIConfig, config *ASRConfig, usage *common.ModelUsage) (*ASRResponse, error) {
	startUsage(usage, "asr")
	if name == nil || strings.TrimSpace(*name) == "" || api == nil || api.APIKey == nil || strings.TrimSpace(*api.APIKey) == "" || g.URLSuffix.ASR == "" {
		return nil, errors.New("GreenPT: missing speech configuration")
	}
	if err := ValidateMediaBytes(audio); err != nil {
		return nil, err
	}
	params, media, err := greenListenOptions(*name, config)
	if err != nil {
		return nil, err
	}
	endpoint, err := resolveModelBaseURL(g.BaseURL, api.Region)
	if err != nil {
		return nil, err
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	req, err := http.NewRequestWithContext(requestContext(local), http.MethodPost, joinModelURL(endpoint, g.URLSuffix.ASR)+"?"+params.Encode(), bytes.NewReader(audio))
	if err != nil {
		return nil, errors.New("GreenPT: invalid endpoint")
	}
	req.Header.Set("Content-Type", media)
	req.Header.Set("Authorization", "Token "+strings.TrimSpace(*api.APIKey))
	resp, err := g.httpClient.Do(req)
	if err != nil {
		if cause := req.Context().Err(); cause != nil {
			return nil, cause
		}
		return nil, errors.New("GreenPT: transcription request failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("GreenPT: transcription failed (HTTP %d)", resp.StatusCode)
	}
	var body struct {
		Results struct {
			Channels []struct {
				Alternatives []struct {
					Transcript string `json:"transcript"`
				} `json:"alternatives"`
			} `json:"channels"`
		} `json:"results"`
	}
	err = decodeBoundedModelJSON(resp.Body, &body)
	if cause := req.Context().Err(); cause != nil {
		return nil, cause
	}
	invalid := errors.New("GreenPT: invalid transcription result")
	if err != nil || len(body.Results.Channels) == 0 || len(body.Results.Channels[0].Alternatives) == 0 {
		return nil, invalid
	}
	text := strings.TrimSpace(body.Results.Channels[0].Alternatives[0].Transcript)
	if text == "" {
		return nil, invalid
	}
	return &ASRResponse{Text: &text}, nil
}

var _ ASRDriver = (*GreenPTModel)(nil)
