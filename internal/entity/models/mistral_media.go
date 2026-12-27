package models

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"strings"
	"unicode"

	"multirag/internal/common"
)

// The voice belongs to this instance. Only the token belongs in Authorization.
func MistralCredentials(raw string) (key, voice string, err error) {
	invalid := errors.New("invalid Mistral credentials")
	key = strings.TrimSpace(raw)
	if strings.HasPrefix(key, "{") || strings.HasPrefix(key, "[") {
		var fields map[string]string
		if decodeStrictModelJSON(strings.NewReader(key), &fields) != nil {
			return "", "", invalid
		}
		for field := range fields {
			if field != "api_key" && field != "voice_id" {
				return "", "", invalid
			}
		}
		key, voice = fields["api_key"], fields["voice_id"]
		if _, ok := fields["voice_id"]; ok && !validMistralVoice(voice) {
			return "", "", invalid
		}
	}
	if key == "" || strings.ContainsAny(key, "{}[]") || strings.IndexFunc(key, func(r rune) bool { return unicode.IsSpace(r) || unicode.IsControl(r) }) >= 0 {
		return "", "", invalid
	}
	return key, voice, nil
}

func validMistralVoice(id string) bool {
	return id != "" && len(id) <= 256 && strings.IndexFunc(id, func(r rune) bool { return unicode.IsSpace(r) || unicode.IsControl(r) }) < 0
}

func mistralAPI(api *APIConfig) (*APIConfig, string, error) {
	if api == nil || api.APIKey == nil {
		return nil, "", errors.New("Mistral API key required")
	}
	key, voice, err := MistralCredentials(*api.APIKey)
	if err != nil {
		return nil, "", err
	}
	local := *api
	local.APIKey = &key
	return &local, voice, nil
}

func (m *MistralModel) TranscribeAudio(ctx context.Context, name *string, audio []byte, api *APIConfig, config *ASRConfig, usage *common.ModelUsage) (*ASRResponse, error) {
	startUsage(usage, "asr")
	if name == nil || strings.Contains(strings.ToLower(*name), "realtime") {
		return nil, errors.New("a Mistral file transcription model is required")
	}
	local, _, err := mistralAPI(api.withContext(ctx))
	if err != nil {
		return nil, err
	}
	if config != nil {
		if _, ok := config.Params["file_base64"]; ok {
			return nil, errors.New("Mistral transcription requires a single audio input")
		}
		if len(config.Language) > 1 {
			return nil, errors.New("Mistral transcription accepts a single language")
		}
	}
	model := strings.TrimSpace(*name)
	return multipartASR(m.httpClient, m.BaseURL, m.URLSuffix.ASR, &model, audio, local, config, mediaHTTPOptions{accept: "application/json"})
}

func (m *MistralModel) AudioSpeech(ctx context.Context, name *string, text string, api *APIConfig, config *TTSConfig, usage *common.ModelUsage) (*TTSResponse, error) {
	startUsage(usage, "tts")
	local, voice, err := mistralAPI(api.withContext(ctx))
	if err != nil {
		return nil, err
	}
	body, format, err := speechInput(name, text, config)
	if err != nil {
		return nil, err
	}
	if format != "mp3" && format != "wav" && format != "pcm" {
		return nil, errors.New("unsupported Mistral speech format")
	}
	for _, key := range []string{"ref_audio", "voice", "reference_audio"} {
		if _, ok := body[key]; ok {
			return nil, errors.New("Mistral speech requires an existing voice ID")
		}
	}
	if v, ok := body["voice_id"]; ok {
		voice, _ = v.(string)
	}
	if config != nil && config.Voice != "" {
		voice = config.Voice
	}
	if !validMistralVoice(voice) {
		return nil, errors.New("Mistral speech requires a voice ID")
	}
	delete(body, "format")
	body["model"] = strings.TrimSpace(*name)
	body["input"] = text
	body["stream"] = false
	body["voice_id"] = voice
	body["response_format"] = format

	bounded, cancel := modelLongOpConfig(ctx, local)
	defer cancel()
	resp, err := mediaJSONRequest(m.httpClient, m.BaseURL, m.URLSuffix.TTS, bounded, body, "", mediaHTTPOptions{accept: "application/json"})
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result struct {
		AudioData string          `json:"audio_data"`
		Error     json.RawMessage `json:"error"`
		Code      int             `json:"code"`
	}
	if decodeStrictModelJSON(resp.Body, &result) != nil || result.Code != 0 || len(result.Error) > 0 && string(result.Error) != "null" || strings.ContainsAny(result.AudioData, "\r\n") {
		return nil, errors.New("invalid Mistral speech response")
	}
	audio, err := base64.StdEncoding.Strict().DecodeString(result.AudioData)
	if err != nil || ValidateMediaBytes(audio) != nil || !validMistralAudio(audio, format) {
		return nil, errors.New("invalid Mistral speech audio")
	}
	if err := requestContext(bounded).Err(); err != nil {
		return nil, err
	}
	return &TTSResponse{Audio: audio, Format: format}, nil
}

// A JSON response can contain base64 text or a truncated first audio frame.
// Verify the requested container before handing the bytes to the player.
func validMistralAudio(audio []byte, format string) bool {
	if format == "pcm" {
		return len(audio) > 0 && len(audio)%2 == 0
	}
	if format == "wav" {
		return len(audio) > 44 && string(audio[:4]) == "RIFF" && string(audio[8:12]) == "WAVE"
	}
	if len(audio) >= 10 && string(audio[:3]) == "ID3" {
		size := 0
		for _, b := range audio[6:10] {
			if b >= 128 {
				return false
			}
			size = size*128 + int(b)
		}
		if size+10 >= len(audio) {
			return false
		}
		audio = audio[size+10:]
	}
	// ISO/IEC 11172-3 / 13818-3 Layer III frame header. A provider may vary
	// bitrate across frames, so determine the length separately for each one.
	for len(audio) > 0 {
		if len(audio) < 4 || audio[0] != 0xff || audio[1]&0xe6 != 0xe2 {
			return false
		}
		version, rate, bit := audio[1]>>3&3, audio[2]>>2&3, audio[2]>>4
		if version == 1 || rate == 3 || bit == 0 || bit == 15 {
			return false
		}
		hz := [3]int{44100, 48000, 32000}[rate]
		kbps := [15]int{0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320}[bit]
		if version != 3 {
			kbps = [15]int{0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160}[bit]
			if version == 0 {
				hz /= 2
			}
		}
		size := 144000*kbps/hz + int(audio[2]>>1&1)
		if len(audio) < size {
			return false
		}
		audio = audio[size:]
		if len(audio) == 128 && string(audio[:3]) == "TAG" {
			return true
		}
	}
	return len(audio) == 0
}
