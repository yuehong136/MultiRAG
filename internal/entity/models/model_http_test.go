package models

import (
	"net/http"
	"testing"

	"multirag/internal/testsupport/modelhttp"
	"multirag/internal/utility"
)

func TestMain(m *testing.M) {
	cleanup := modelhttp.RouteFixtures()
	defer cleanup()
	m.Run()
}

func TestModelTransportPolicySelection(t *testing.T) {
	urls := map[string]string{"default": "http://fixture.invalid"}
	suffix := URLSuffix{}
	hosted := hostedModelTransport()
	local := localModelTransport()
	if hosted == local || hosted != utility.GetSSRFHTTPClient().Transport || local != utility.GetSchemeSafeHTTPClient().Transport {
		t.Fatal("model policy pools must be shared separately")
	}
	for provider, client := range map[string]*http.Client{
		"DeepSeek":              NewDeepSeekModel(urls, suffix).httpClient,
		"OpenAI-API-Compatible": NewOpenAIAPICompatibleModel(urls, suffix).httpClient,
		"MinerU":                NewMinerUModel(urls, suffix).httpClient,
		"PaddleOCR":             NewPaddleOCRModel(urls, suffix).httpClient,
		"HuggingFace router":    NewHuggingFaceModel(map[string]string{"default": "https://fixture.invalid/v1"}, suffix).httpClient,
		"Bedrock":               NewBedrockModel(urls, suffix).httpClient,
		"Replicate":             NewReplicateModel(urls, suffix).httpClient,
	} {
		if client.Transport != hosted || client.CheckRedirect == nil {
			t.Errorf("%s missing hosted endpoint guard", provider)
		}
	}
	for provider, client := range map[string]*http.Client{
		"Ollama":          NewOllamaModel(urls, suffix).httpClient,
		"vLLM":            NewVLLMModel(urls, suffix).httpClient,
		"LocalAI":         NewLocalAIModel(urls, suffix).httpClient,
		"Xinference":      NewXinferenceModel(urls, suffix).httpClient,
		"LMStudio":        NewLMStudioModel(urls, suffix).httpClient,
		"MinerU":          NewMinerULocalModel(urls, suffix).httpClient,
		"PaddleOCR":       NewPaddleOCRLocalModel(urls, suffix).httpClient,
		"HuggingFace TEI": NewHuggingFaceModel(urls, suffix).httpClient,
		"ModelScope":      NewModelScopeModel(urls, suffix).httpClient,
		"FunASR":          NewFunASRModel(urls, suffix).httpClient,
		"GPUStack":        NewGPUStackModel(urls, suffix).httpClient,
	} {
		if client.Transport != local || client.CheckRedirect == nil {
			t.Errorf("%s missing local endpoint guard", provider)
		}
	}
}
