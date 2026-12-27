package models

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"multirag/internal/common"
)

const AIMLAPIProvider = "aimlapi.com"
const aimlapiOfficial = "https://api.aimlapi.com/v1"
const aimlapiSource = "agent/multirag"

var aimlapiSourceID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:+/-]{0,127}$`)

// AIMLAPIAttribution is a single snapshot for both the device request and its
// browser consent URL. No third-party integration ID is assumed.
type AIMLAPIAttribution struct {
	Source    string
	PartnerID string
}

func LoadAIMLAPIAttribution() (AIMLAPIAttribution, error) {
	a := AIMLAPIAttribution{Source: strings.TrimSpace(os.Getenv("AIMLAPI_SOURCE")), PartnerID: strings.TrimSpace(os.Getenv("AIMLAPI_PARTNER_ID"))}
	if a.Source == "" {
		a.Source = aimlapiSource
	}
	if !aimlapiSourceID.MatchString(a.Source) || len(a.PartnerID) > 256 || strings.IndexFunc(a.PartnerID, func(r rune) bool { return r < 33 || r > 126 }) >= 0 {
		return AIMLAPIAttribution{}, errors.New("invalid AIMLAPI attribution")
	}
	return a, nil
}

func (a AIMLAPIAttribution) SetHeaders(header http.Header) {
	header.Set("X-AIMLAPI-Source", a.Source)
	header.Del("X-AIMLAPI-Partner-ID")
	if a.PartnerID != "" {
		header.Set("X-AIMLAPI-Partner-ID", a.PartnerID)
	}
}

// User-selected gateways must not receive the operator's partner identifier.
// Compare the complete target including any path prefix on a shared proxy.
type aimlapiTransport struct{ http.RoundTripper }

func (t aimlapiTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	attribution := AIMLAPIAttribution{Source: aimlapiSource}
	for _, base := range []string{aimlapiOfficial, AIMLAPIEndpoint("")} {
		target := req.URL.String()
		if target == base+"/models" || target == base+"/chat/completions" || target == base+"/embeddings" {
			var err error
			attribution, err = LoadAIMLAPIAttribution()
			if err != nil {
				return nil, err
			}
			break
		}
	}
	clone := req.Clone(req.Context())
	attribution.SetHeaders(clone.Header)
	return t.RoundTripper.RoundTrip(clone)
}

// AIMLAPIEndpoint selects the operator's default only when no instance endpoint
// was supplied. Explicit versions and proxy prefixes must survive normalization.
func AIMLAPIEndpoint(base string) string {
	if base == "" {
		base = os.Getenv("AIMLAPI_API_URL")
	}
	if base == "" {
		base = aimlapiOfficial
	}
	base = strings.TrimRight(base, "/")
	if parsed, err := url.Parse(base); err == nil && parsed.Host != "" && !compatibleAPIVersion.MatchString(parsed.Path) {
		base += "/v1"
	}
	return base
}

type AIMLAPIModel struct{ *openAIChatDriver }

var _ ModelDriver = (*AIMLAPIModel)(nil)

func NewAIMLAPIModel(urls map[string]string, suffix URLSuffix) *AIMLAPIModel {
	base := maps.Clone(urls)
	if len(base) == 0 {
		base = map[string]string{"default": ""}
	}
	for region, endpoint := range base {
		base[region] = AIMLAPIEndpoint(endpoint)
	}
	driver := newOpenAIChatDriver(base, suffix, AIMLAPIProvider, hostedChatBody)
	driver.reasoningAlias, driver.strictStream, driver.rejectNonzeroCode = true, true, true
	driver.streamIdleTimeout = 60 * time.Second
	driver.waitForStreamEOF = true
	driver.reasoningFallback, driver.terminalWithoutDelta = true, true
	driver.httpClient.CheckRedirect = rejectModelRedirect
	driver.httpClient.Transport = aimlapiTransport{driver.httpClient.Transport}
	return &AIMLAPIModel{driver}
}

func (a *AIMLAPIModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, usage *common.ModelUsage) ([]EmbeddingData, error) {
	return embedHTTPWithConfig(a.httpClient, a.BaseURL, a.URLSuffix.Embedding, name, texts, api.withContext(ctx), config, embeddingHTTPOptions{usage: usage, rejectNonzeroCode: true})
}

func (a *AIMLAPIModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	_, err := a.ListModels(ctx, api)
	return err
}

func (a *AIMLAPIModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := a.request(http.MethodGet, a.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var payload json.RawMessage
	if err := decodeBoundedModelJSON(resp.Body, &payload); err != nil {
		return nil, errors.New("invalid AIMLAPI inventory")
	}
	rows, err := aimlInventory(payload)
	if err != nil {
		return nil, err
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return rows, nil
}

type aimlModelEntry struct {
	ID   string `json:"id"`
	Type string `json:"type"`
	Info struct {
		ContextLength *int `json:"contextLength"`
	} `json:"info"`
}

var aimlVisionHints = []string{
	"gpt-4o", "gpt-4.1", "gpt-4-turbo", "gpt-5", "chatgpt-4o",
	"claude-3", "claude-opus-4", "claude-sonnet-4", "claude-haiku-4",
	"gemini", "qwen-vl", "qwen2-vl", "qwen2.5-vl", "qwen3-vl", "internvl",
	"llava", "pixtral", "minicpm-v", "glm-4v", "glm-4.1v", "llama-3.2", "llama-4", "grok-2-vision", "grok-4", "vision", "-vl",
}

// Each row describes one endpoint. Only advertise modalities this driver
// actually transports; a transcript or speech endpoint is not a chat model.
func aimlInventory(payload json.RawMessage) ([]ListModelResponse, error) {
	var envelope struct {
		Data     []*aimlModelEntry `json:"data"`
		Error    json.RawMessage   `json:"error"`
		Total    json.RawMessage   `json:"total"`
		More     json.RawMessage   `json:"has_more"`
		Next     json.RawMessage   `json:"next"`
		NextPage json.RawMessage   `json:"next_page"`
	}
	var err error
	if len(payload) > 0 && payload[0] == '[' {
		err = json.Unmarshal(payload, &envelope.Data)
	} else {
		err = json.Unmarshal(payload, &envelope)
	}
	if err != nil || envelope.Data == nil || len(envelope.Data) > 2000 || modelResponseHasError(envelope.Error) {
		return nil, errors.New("invalid AIMLAPI inventory")
	}
	if len(envelope.More) > 0 && string(envelope.More) != "false" || len(envelope.Total) > 0 && string(envelope.Total) != strconv.Itoa(len(envelope.Data)) {
		return nil, errors.New("incomplete AIMLAPI inventory")
	}
	for _, next := range []json.RawMessage{envelope.Next, envelope.NextPage} {
		switch string(next) {
		case "", "null", `""`, "false", "0":
		default:
			return nil, errors.New("incomplete AIMLAPI inventory")
		}
	}
	indices := make(map[string]int)
	result := make([]ListModelResponse, 0, len(envelope.Data))
	for _, entry := range envelope.Data {
		if entry == nil {
			return nil, errors.New("invalid AIMLAPI model record")
		}
		var typ string
		switch entry.Type {
		case "openai/chat-completions", "openai/responses/submit", "anthropic/messages":
			typ = "chat"
		case "openai/embeddings":
			typ = "embedding"
		default:
			continue
		}
		name := entry.ID
		if name == "" {
			continue
		}
		if name != strings.TrimSpace(name) || utf8.RuneCountInString(name) > 128 || strings.ContainsRune(name, '@') || strings.IndexFunc(name, unicode.IsControl) >= 0 {
			return nil, errors.New("invalid AIMLAPI model ID")
		}
		idx, ok := indices[name]
		if !ok {
			limit := 8192
			if length := entry.Info.ContextLength; length != nil && *length != 0 {
				if *length < 0 || *length > 2147483647 {
					return nil, errors.New("invalid AIMLAPI context length")
				}
				limit = *length
			}
			idx = len(result)
			indices[name] = idx
			result = append(result, ListModelResponse{Name: name, MaxTokens: &limit})
		}
		row := &result[idx]
		if slices.Contains(row.ModelTypes, typ) {
			continue
		}
		row.ModelTypes = append(row.ModelTypes, typ)
		if typ == "chat" {
			lower := strings.ToLower(name)
			if slices.ContainsFunc(aimlVisionHints, func(hint string) bool { return strings.Contains(lower, hint) }) {
				row.ModelTypes = append(row.ModelTypes, "image2text")
			}
		}
	}
	return result, nil
}
