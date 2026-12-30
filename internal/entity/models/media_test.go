package models

import (
	"context"
	"encoding/base64"
	"testing"
)

func TestInputAudioContentValidation(t *testing.T) {
	for _, format := range []string{"wav", "mp3"} {
		if _, err := ContentParts([]map[string]any{{"type": "input_audio", "input_audio": map[string]any{"format": format, "data": base64.StdEncoding.EncodeToString([]byte("controlled"))}}}); err != nil {
			t.Fatal(err)
		}
	}
	for _, audio := range []any{nil, "wrong", map[string]any{}, map[string]any{"format": "ogg", "data": "YQ=="}, map[string]any{"format": "wav", "data": "%%%"}, map[string]any{"format": "wav", "data": ""}} {
		if _, err := ContentParts([]map[string]any{{"type": "input_audio", "input_audio": audio}}); err == nil {
			t.Error("invalid audio accepted", audio)
		}
	}
}
func TestBuiltInMediaCapabilitiesAreExplicit(t *testing.T) {
	for _, provider := range []string{"togetherai", "ppio", "tokenpony", "groq", "LocalAI", "Voyage AI", "mistral", "paddleocr", "NovitaAI", "longcat", "cohere", "Fish Audio", "stepfun", "baichuan", "upstage", "lm-studio", "xai", "ollama", "vllm", "volcengine", "openrouter", "nvidia", "huggingface", "BaiduYiyan", "openai", "openai-api-compatible", "Gemini", "zhipu-ai", "deepseek", "moonshot", "minimax", "GiteeAI", "siliconflow", "Tongyi-Qianwen", "RAGcon", "FunASR", "unsupported-provider"} {
		driver, err := NewModelFactory().CreateModelDriver(provider, map[string]string{"default": "http://127.0.0.1:1"}, URLSuffix{})
		if err != nil {
			t.Fatal(err)
		}
		if _, ok := driver.(ASRDriver); ok != (provider == "openai-api-compatible" || provider == "mistral" || provider == "RAGcon" || provider == "FunASR" || provider == "Tongyi-Qianwen" || provider == "xai" || provider == "openai" || provider == "groq" || provider == "Fish Audio" || provider == "cohere" || provider == "siliconflow" || provider == "togetherai" || provider == "zhipu-ai" || provider == "openrouter") {
			t.Error("unexpected ASR capability", provider)
		}
		if _, ok := driver.(TTSDriver); ok != (provider == "openai-api-compatible" || provider == "mistral" || provider == "RAGcon" || provider == "Tongyi-Qianwen" || provider == "xai" || provider == "openai" || provider == "groq" || provider == "Fish Audio" || provider == "minimax" || provider == "openrouter" || provider == "stepfun" || provider == "siliconflow" || provider == "togetherai" || provider == "zhipu-ai") {
			t.Error("unexpected TTS capability", provider)
		}
		if _, ok := driver.(ASRStreamDriver); ok != (provider == "RAGcon" || provider == "Tongyi-Qianwen" || provider == "openai") {
			t.Error("unexpected streaming ASR capability", provider)
		}
		if _, ok := driver.(TTSStreamDriver); ok != (provider == "RAGcon" || provider == "Tongyi-Qianwen" || provider == "xai" || provider == "openai" || provider == "Fish Audio" || provider == "minimax" || provider == "stepfun" || provider == "siliconflow" || provider == "togetherai" || provider == "zhipu-ai") {
			t.Error("unexpected streaming TTS capability", provider)
		}
		expectedOCR := provider == "zhipu-ai" || provider == "GiteeAI" || provider == "BaiduYiyan" || provider == "mistral" || provider == "paddleocr"
		if _, ok := driver.(OCRDriver); ok != expectedOCR {
			t.Error("unexpected OCR capability", provider)
		}
		if _, ok := driver.(OCRURLDriver); ok != expectedOCR {
			t.Error("unexpected OCR URL capability", provider)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := requestContext(&APIConfig{Context: ctx}).Err(); err == nil {
		t.Fatal("cancel lost")
	}
}

func TestMediaTextPresence(t *testing.T) {
	empty := ""
	if err := ValidateASRResponse(&ASRResponse{Text: &empty}); err != nil {
		t.Fatal("silent transcription rejected", err)
	}
	if err := ValidateOCRResponse(&OCRResponse{Text: &empty}); err != nil {
		t.Fatal("blank page rejected", err)
	}
	if ValidateASRResponse(&ASRResponse{}) == nil || ValidateOCRResponse(&OCRResponse{}) == nil {
		t.Fatal("missing text treated as explicit empty")
	}
}
