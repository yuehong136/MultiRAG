package models

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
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
	base, key, err := m.nativeAudioEndpoint(api, m.URLSuffix.ASR)
	if err != nil {
		return nil, err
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

// Native audio and compatible chat can share one instance. Preserve its mount
// and region while replacing only the protocol part of the base URL.
func (m *AliyunModel) nativeAudioEndpoint(api *APIConfig, suffix string) (string, string, error) {
	endpoint, key, err := m.endpoint(api, suffix)
	if err != nil {
		return "", "", err
	}
	suffix = strings.TrimLeft(suffix, "/")
	if strings.HasPrefix(suffix, "api/v1/") {
		root := strings.TrimSuffix(endpoint, "/"+suffix)
		root = strings.TrimSuffix(strings.TrimSuffix(root, "/compatible-mode/v1"), "/api/v1")
		endpoint = root + "/" + suffix
	}
	return endpoint, key, nil
}

// Real-time, custom-voice and expired flash endpoints use different contracts.
var qwenSpeechModel = regexp.MustCompile(`^(qwen-tts|qwen3-tts-(instruct-)?flash)(-[0-9]{4}-[0-9]{2}-[0-9]{2})?$`)

func (m *AliyunModel) AudioSpeech(ctx context.Context, name *string, text string, api *APIConfig, config *TTSConfig, _ *common.ModelUsage) (*TTSResponse, error) {
	if name == nil || !qwenSpeechModel.MatchString(*name) {
		return nil, fmt.Errorf("%w: select a non-realtime Qwen speech model", ErrUnsupportedCapability)
	}
	if err := ValidateSpeechText(text); err != nil {
		return nil, err
	}
	if err := ValidateTTSConfig(config); err != nil {
		return nil, err
	}
	if format, err := RequestedSpeechFormat(config); err != nil || format != "" && format != "wav" {
		return nil, fmt.Errorf("%w: Qwen speech requires WAV", ErrUnsupportedCapability)
	}
	input := map[string]string{"text": text, "voice": "Cherry"}
	if config != nil {
		if voice := strings.TrimSpace(config.Voice); voice != "" {
			input["voice"] = voice
		}
		if value, found := config.Params["language_type"]; found {
			lang, ok := value.(string)
			if !ok {
				return nil, errors.New("language_type must be a string")
			}
			if lang = strings.TrimSpace(lang); lang != "" {
				input["language_type"] = lang
			}
		}
	}
	local, cancel := modelLongOpConfig(ctx, api)
	defer cancel()
	endpoint, key, err := m.nativeAudioEndpoint(local, m.URLSuffix.TTS)
	if err != nil {
		return nil, err
	}
	body, err := json.Marshal(map[string]any{"model": *name, "input": input})
	if err != nil {
		return nil, err
	}
	bounded := requestContext(local)
	req, err := http.NewRequestWithContext(bounded, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, errors.New("invalid Qwen speech endpoint")
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+key)
	resp, err := m.httpClient.Do(req)
	if err != nil {
		if bounded.Err() != nil {
			return nil, bounded.Err()
		}
		return nil, errors.New("Qwen speech request failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("Qwen speech failed with HTTP %d", resp.StatusCode)
	}
	var result struct {
		Code   string          `json:"code"`
		Error  json.RawMessage `json:"error"`
		Output struct {
			Audio struct {
				URL string `json:"url"`
			} `json:"audio"`
		} `json:"output"`
	}
	err = decodeBoundedModelJSON(resp.Body, &result)
	if bounded.Err() != nil {
		return nil, bounded.Err()
	}
	if err != nil || result.Code != "" || len(result.Error) > 0 && string(result.Error) != "null" {
		return nil, errors.New("invalid Qwen speech response")
	}
	return m.downloadSpeech(bounded, result.Output.Audio.URL)
}

// Signed download URLs are credentials. Do not reuse synthesis request
// headers, follow redirects or include the URL in transport errors.
func (m *AliyunModel) downloadSpeech(ctx context.Context, location string) (*TTSResponse, error) {
	target, err := url.Parse(location)
	if err != nil || target.Hostname() == "" || target.User != nil || target.Fragment != "" || (target.Scheme != "https" && target.Scheme != "http") {
		return nil, errors.New("invalid Qwen speech download URL")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, location, nil)
	if err != nil {
		return nil, errors.New("invalid Qwen speech download URL")
	}
	resp, err := m.httpClient.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, errors.New("Qwen speech download failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("Qwen speech download failed with HTTP %d", resp.StatusCode)
	}
	if resp.ContentLength > MaxMediaBytes {
		return nil, errors.New("Qwen speech audio exceeds limit")
	}
	result, err := readSpeechBytes(resp, "wav")
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil || !qwenSpeechWAV(result.Audio) {
		return nil, errors.New("invalid Qwen speech WAV")
	}
	return result, nil
}

// Walk the RIFF chunks instead of assuming an unannotated 44-byte header.
func qwenSpeechWAV(data []byte) bool {
	if len(data) < 44 || string(data[:4]) != "RIFF" || string(data[8:12]) != "WAVE" || int(binary.LittleEndian.Uint32(data[4:8])) != len(data)-8 {
		return false
	}
	align := 0
	for data = data[12:]; len(data) >= 8; {
		size := int(binary.LittleEndian.Uint32(data[4:8]))
		if size < 0 || size > len(data)-8 {
			return false
		}
		switch string(data[:4]) {
		case "fmt ":
			if size < 16 || binary.LittleEndian.Uint16(data[8:10]) != 1 || binary.LittleEndian.Uint32(data[12:16]) == 0 {
				return false
			}
			align = int(binary.LittleEndian.Uint16(data[20:22]))
			if align == 0 || align*8 != int(binary.LittleEndian.Uint16(data[10:12]))*int(binary.LittleEndian.Uint16(data[22:24])) {
				return false
			}
		case "data":
			return align > 0 && size > 0 && size%align == 0
		}
		padded := size + (size & 1)
		if padded > len(data)-8 {
			return false
		}
		data = data[8+padded:]
	}
	return false
}

func (m *AliyunModel) AudioSpeechWithSender(ctx context.Context, name *string, text string, api *APIConfig, config *TTSConfig, usage *common.ModelUsage, send func(*TTSResponse) error) error {
	if send == nil {
		return errors.New("speech sender required")
	}
	audio, err := m.AudioSpeech(ctx, name, text, api, config, usage)
	if err != nil {
		return err
	}
	if err = ctx.Err(); err != nil {
		return err
	}
	return send(audio)
}
