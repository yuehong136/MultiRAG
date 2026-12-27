package models

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// Only the Fun-ASR-Flash family uses this DashScope native payload. Other
// entries in the regional inventory can use different speech protocols.
func (m *AliyunModel) funASRRequest(name *string, audio []byte, api *APIConfig, config *ASRConfig, stream bool) (*http.Response, error) {
	if name == nil || !strings.HasPrefix(*name, "fun-asr-flash") {
		return nil, fmt.Errorf("%w: Tongyi-Qianwen ASR requires Fun-ASR-Flash", ErrUnsupportedCapability)
	}
	if err := ValidateMediaBytes(audio); err != nil {
		return nil, err
	}
	if base64.StdEncoding.EncodedLen(len(audio)) > 10<<20 {
		return nil, errors.New("Fun-ASR-Flash encoded audio exceeds 10 MiB")
	}
	if err := ValidateASRConfig(config); err != nil {
		return nil, err
	}
	format := "wav"
	if config != nil && config.Format != "" {
		format = config.Format
	}
	mimeType := "audio/wav"
	if format == "mp3" {
		mimeType = "audio/mpeg"
	}
	base, key, err := m.endpoint(api, m.URLSuffix.ASR)
	if err != nil {
		return nil, err
	}
	// Instance URLs saved by compatible chat clients can already include a
	// protocol suffix, while the regional catalog only declares a host.
	if strings.HasPrefix(m.URLSuffix.ASR, "api/v1/") {
		root := strings.TrimSuffix(base, "/"+m.URLSuffix.ASR)
		root = strings.TrimSuffix(strings.TrimSuffix(root, "/compatible-mode/v1"), "/api/v1")
		base = root + "/" + m.URLSuffix.ASR
	}
	input := "data:" + mimeType + ";base64," + base64.StdEncoding.EncodeToString(audio)
	part := map[string]any{"type": "input_audio", "input_audio": map[string]string{"data": input}}
	messages := []map[string]any{{"role": "user", "content": []any{part}}}
	body, err := json.Marshal(map[string]any{"model": *name, "input": map[string]any{"messages": messages}, "parameters": map[string]string{"format": format}})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(requestContext(api), http.MethodPost, base, bytes.NewReader(body))
	if err != nil {
		return nil, errors.New("invalid DashScope audio endpoint")
	}
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-DashScope-SSE", "disable")
	if stream {
		req.Header.Set("X-DashScope-SSE", "enable")
	}
	client := *m.httpClient
	client.CheckRedirect = rejectModelRedirect
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("Fun-ASR-Flash failed with HTTP %d", resp.StatusCode)
	}
	return resp, nil
}

type funASRResult struct {
	Code   string          `json:"code"`
	Error  json.RawMessage `json:"error"`
	Text   string          `json:"text"`
	Output struct {
		Text string `json:"text"`
	} `json:"output"`
}

func (r funASRResult) transcript() (string, error) {
	if r.Code != "" || len(r.Error) > 0 && string(r.Error) != "null" {
		return "", errors.New("Fun-ASR-Flash provider error")
	}
	if r.Text != "" {
		return strings.TrimSpace(r.Text), nil
	}
	return strings.TrimSpace(r.Output.Text), nil
}

func (m *AliyunModel) TranscribeAudio(ctx context.Context, name *string, audio []byte, api *APIConfig, config *ASRConfig, modelUsage *common.ModelUsage) (*ASRResponse, error) {
	local, cancel := modelLongOpConfig(ctx, api)
	defer cancel()
	resp, err := m.funASRRequest(name, audio, local, config, false)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result funASRResult
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, err
	}
	text, err := result.transcript()
	if err != nil {
		return nil, err
	}
	if text == "" {
		return nil, errors.New("missing Fun-ASR-Flash transcript")
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return &ASRResponse{Text: &text}, nil
}

func (m *AliyunModel) TranscribeAudioWithSender(ctx context.Context, name *string, audio []byte, api *APIConfig, config *ASRConfig, modelUsage *common.ModelUsage, send func(*ASRResponse) error) error {
	api = api.withContext(ctx)

	if send == nil {
		return errors.New("ASR sender required")
	}
	local, cancel := modelLongOpConfig(ctx, api)
	defer cancel()
	resp, err := m.funASRRequest(name, audio, local, config, true)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	full := ""
	err = scanMediaSSE(resp, func(_ string, raw []byte) error {
		if err := requestContext(local).Err(); err != nil {
			return err
		}
		if string(raw) == "[DONE]" {
			return errAudioTerminal
		}
		var result funASRResult
		if err := json.Unmarshal(raw, &result); err != nil {
			return err
		}
		text, err := result.transcript()
		if err != nil || text == "" || text == full {
			return err
		}
		// DashScope is cumulative. The Go media sender carries deltas only.
		delta, ok := strings.CutPrefix(text, full)
		if !ok {
			return errors.New("non-cumulative Fun-ASR-Flash transcript")
		}
		full = text
		return send(&ASRResponse{Text: &delta})
	})
	if err != nil && !errors.Is(err, errAudioTerminal) {
		return err
	}
	if full == "" {
		return errors.New("missing Fun-ASR-Flash transcript")
	}
	return requestContext(local).Err()
}
