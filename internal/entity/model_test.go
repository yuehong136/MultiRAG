package entity

import (
	modelModule "multirag/internal/entity/models"

	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestProviderModelClassWithoutHyphen(t *testing.T) {
	directory := t.TempDir()
	config := `{"name":"DeepSeek","url":{"default":"https://example.invalid"},"models":[{"name":"plain","model_types":["chat"]}]}`
	if err := os.WriteFile(filepath.Join(directory, "provider.json"), []byte(config), 0o600); err != nil {
		t.Fatal(err)
	}
	manager, err := modelModule.NewProviderManager(directory)
	if err != nil {
		t.Fatalf("NewProviderManager() error = %v", err)
	}
	model, err := manager.GetModelByName("DeepSeek", "plain")
	if err != nil || model.Class == nil || *model.Class != "plain" {
		t.Fatalf("model without hyphen = %#v, %v", model, err)
	}
}

func TestProviderModelsKeepInitializedTypeMaps(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatalf("NewProviderManager() error = %v", err)
	}

	model, err := manager.GetModelByName("zhipu-ai", "glm-4.6v-flash")
	if err != nil {
		t.Fatalf("GetModelByName() error = %v", err)
	}
	if !model.ModelTypeMap["chat"] || !model.ModelTypeMap["vision"] {
		t.Fatalf("ModelTypeMap = %#v, want chat and vision", model.ModelTypeMap)
	}

	provider := manager.FindProvider("zhipu-ai")
	if provider == nil {
		t.Fatal("FindProvider() returned nil")
	}
	if got := provider.URL["default"]; got != "https://open.bigmodel.cn/api/paas/v4" {
		t.Fatalf("default provider URL = %q", got)
	}
}

func TestProviderModelsResolveThinkingFeatures(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatalf("NewProviderManager() error = %v", err)
	}

	thinkingModel, err := manager.GetModelByName("zhipu-ai", "glm-4.5-air")
	if err != nil {
		t.Fatalf("GetModelByName() error = %v", err)
	}
	if thinkingModel.Thinking == nil || !thinkingModel.Thinking.DefaultValue || !thinkingModel.Thinking.ClearThinking {
		t.Fatalf("Thinking = %#v", thinkingModel.Thinking)
	}

	plainModel, err := manager.GetModelByName("zhipu-ai", "glm-4-plus")
	if err != nil {
		t.Fatalf("GetModelByName() error = %v", err)
	}
	if plainModel.Thinking != nil {
		t.Fatalf("Thinking = %#v, want nil", plainModel.Thinking)
	}

	models, err := manager.ListModels("zhipu-ai")
	if err != nil {
		t.Fatalf("ListModels() error = %v", err)
	}
	for _, model := range models {
		if model["name"] == "glm-4.7" {
			features, ok := model["features"].([]string)
			if !ok || !slices.Contains(features, "thinking") {
				t.Fatalf("glm-4.7 features = %#v", model["features"])
			}
			return
		}
	}
	t.Fatal("glm-4.7 not found")
}

// SHOW BALANCE 依赖 provider 配置里的 balance suffix：Moonshot 的驱动早已实现
// Balance()，但在补上这份配置之前 FindProvider 返回 nil，命令直接 404。
func TestMoonshotProviderSupportsBalanceLookup(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatalf("NewProviderManager() error = %v", err)
	}

	provider := manager.FindProvider("moonshot")
	if provider == nil {
		t.Fatal("FindProvider(\"moonshot\") returned nil")
	}
	if got := provider.URL["default"]; got != "https://api.moonshot.cn/v1" {
		t.Fatalf("default provider URL = %q", got)
	}
	if got := provider.URLSuffix.Balance; got != "users/me/balance" {
		t.Fatalf("balance suffix = %q, want users/me/balance", got)
	}
	if got := provider.URLSuffix.Models; got != "models" {
		t.Fatalf("models suffix = %q, want models", got)
	}

	model, err := manager.GetModelByName("moonshot", "kimi-k2.6")
	if err != nil {
		t.Fatalf("GetModelByName() error = %v", err)
	}
	if model.Thinking == nil || !model.Thinking.ClearThinking {
		t.Fatalf("kimi-k2.6 thinking = %#v, want clear_thinking enabled", model.Thinking)
	}
}

func TestDeepSeekProviderIsConfigured(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatalf("NewProviderManager() error = %v", err)
	}

	provider := manager.FindProvider("deepseek")
	if provider == nil {
		t.Fatal("FindProvider(\"deepseek\") returned nil")
	}
	if got := provider.URL["default"]; got != "https://api.deepseek.com" {
		t.Fatalf("default provider URL = %q", got)
	}

	model, err := manager.GetModelByName("deepseek", "deepseek-v4-pro")
	if err != nil {
		t.Fatalf("GetModelByName() error = %v", err)
	}
	if !model.ModelTypeMap["chat"] {
		t.Fatalf("ModelTypeMap = %#v, want chat", model.ModelTypeMap)
	}
	if model.Class == nil || *model.Class != "deepseek" {
		t.Fatalf("Class = %#v, want deepseek", model.Class)
	}
}

func TestGiteeAndSiliconFlowProvidersAreConfigured(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatalf("NewProviderManager() error = %v", err)
	}

	for _, testCase := range []struct {
		provider string
		model    string
	}{
		{provider: "GiteeAI", model: "qwen3-8b"},
		{provider: "SILICONFLOW", model: "qwen/qwen3-8b"},
	} {
		provider := manager.FindProvider(testCase.provider)
		if provider == nil || provider.ModelDriver.Name() != testCase.provider {
			t.Fatalf("provider %q = %#v", testCase.provider, provider)
		}
		model, modelErr := manager.GetModelByName(testCase.provider, testCase.model)
		if modelErr != nil || !model.ModelTypeMap["chat"] {
			t.Fatalf("model %q/%q = %#v, %v", testCase.provider, testCase.model, model, modelErr)
		}
	}
}

func TestAliyunProviderIsConfigured(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatalf("NewProviderManager() error = %v", err)
	}
	provider := manager.FindProvider("Tongyi-Qianwen")
	if provider == nil || provider.ModelDriver.Name() != "Tongyi-Qianwen" {
		t.Fatalf("Aliyun provider = %#v", provider)
	}
	if provider.URL["singapore"] != "https://dashscope-intl.aliyuncs.com" {
		t.Fatalf("Aliyun Singapore URL = %q", provider.URL["singapore"])
	}
	if provider.URLSuffix.Chat != "compatible-mode/v1/chat/completions" {
		t.Fatalf("Aliyun chat suffix = %q", provider.URLSuffix.Chat)
	}
	model, err := manager.GetModelByName("Tongyi-Qianwen", "qwen-flash")
	if err != nil || !model.ModelTypeMap["chat"] {
		t.Fatalf("Aliyun model = %#v, %v", model, err)
	}
	if model.Class == nil || *model.Class != "qwen" {
		t.Fatalf("Aliyun model class = %#v", model.Class)
	}
	if model.Thinking == nil || !model.Thinking.DefaultValue {
		t.Fatalf("Aliyun thinking feature = %#v", model.Thinking)
	}
}

func TestMinimaxProviderIsConfigured(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatalf("NewProviderManager() error = %v", err)
	}

	provider := manager.FindProvider("minimax")
	if provider == nil {
		t.Fatal("FindProvider(\"minimax\") returned nil")
	}
	if got := provider.URL["global"]; got != "https://api.minimax.io/" {
		t.Fatalf("global provider URL = %q", got)
	}
	if got := provider.URLSuffix.Files; got != "v1/files/list" {
		t.Fatalf("files suffix = %q", got)
	}

	model, err := manager.GetModelByName("minimax", "minimax-m2.7")
	if err != nil {
		t.Fatalf("GetModelByName() error = %v", err)
	}
	if !model.ModelTypeMap["chat"] || model.Thinking == nil || !model.Thinking.DefaultValue {
		t.Fatalf("MiniMax model = %#v", model)
	}
}

func TestModelLevelThinkingAndGoogleFactory(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		provider, model string
		clear           bool
	}{
		{"Gemini", "gemini-2.5-flash", true}, {"DeepSeek", "deepseek-v4-pro", true},
		{"Moonshot", "kimi-k2.5", true}, {"ZHIPU-AI", "glm-5-turbo", true},
		{"ZHIPU-AI", "glm-5.1", true}, {"ZHIPU-AI", "glm-5.2", true},
		{"ZHIPU-AI", "glm-4.7-flashx", true}, {"MiniMax", "minimax-m2.7", true},
		{"SiliconFlow", "Pro/deepseek-ai/DeepSeek-V4-Pro", true},
		{"SiliconFlow", "Pro/deepseek-ai/DeepSeek-V4-Flash", true},
		{"SiliconFlow", "Pro/moonshotai/Kimi-K2.6", true},
		{"SiliconFlow", "Pro/zai-org/GLM-5.1", true},
	} {
		model, err := manager.GetModelByName(test.provider, test.model)
		if err != nil || model.Thinking == nil || !model.Thinking.DefaultValue || model.Thinking.ClearThinking != test.clear {
			t.Fatalf("%s/%s: %#v %v", test.provider, test.model, model, err)
		}
	}
	provider := manager.FindProvider("Gemini")
	if provider == nil || provider.ModelDriver.Name() != "Gemini" {
		t.Fatal("Google not wired to factory")
	}
	if _, err := manager.GetModelByName("ZHIPU-AI", "glm-3-turbo"); err == nil {
		t.Fatal("retired glm-3-turbo still advertised")
	}
	for _, provider := range []string{"GiteeAI", "SiliconFlow"} {
		catalog := manager.FindProvider(provider)
		if catalog == nil {
			t.Fatalf("%s catalog missing", provider)
		}
		if catalog.Features.Thinking != nil || catalog.Features.ClearThinking != nil {
			t.Fatalf("stale provider thinking defaults remain on %s", provider)
		}
		for _, model := range catalog.Models {
			explicitThinking := provider == "SiliconFlow" && slices.Contains([]string{
				"Pro/deepseek-ai/DeepSeek-V4-Pro", "Pro/deepseek-ai/DeepSeek-V4-Flash",
				"Pro/moonshotai/Kimi-K2.6", "Pro/zai-org/GLM-5.1",
			}, model.Name)
			if !explicitThinking && model.Thinking != nil {
				t.Fatalf("stale provider thinking applied to %s/%s", provider, model.Name)
			}
		}
	}
}

func TestExplicitModelThinkingTakesPrecedenceOverLegacyProviderDefaults(t *testing.T) {
	directory := t.TempDir()
	config := `{"name":"Gemini","url":{"default":"https://example.invalid"},"models":[{"name":"gemini-test","model_types":["chat"],"thinking":{"default_value":false,"clear_thinking":false}}],"features":{"thinking":{"default_value":true,"supported_models":["gemini"]}}}`
	if err := os.WriteFile(filepath.Join(directory, "google.json"), []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	manager, err := modelModule.NewProviderManager(directory)
	if err != nil {
		t.Fatal(err)
	}
	model, err := manager.GetModelByName("Gemini", "gemini-test")
	if err != nil || model.Thinking == nil || model.Thinking.DefaultValue {
		t.Fatalf("explicit model default overwritten: %v %v", model, err)
	}
}

func TestVolcEngineModelThinkingDefaults(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	model, err := manager.GetModelByName("VolcEngine", "doubao-seed-2-0-pro-260215")
	if err != nil || model.Thinking == nil || !model.Thinking.DefaultValue || !model.Thinking.ClearThinking {
		t.Fatalf("thinking: %v %v", model, err)
	}
}

// Provider selection uses provider.Name. Hosted and local OCR identities remain
// separate throughout catalog loading and factory construction.
func TestProviderFixCatalogRoutingAndCapabilities(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct{ name, driver, class string }{
		{"MinerU", "mineru", "mineru"}, {"mineru_local", "mineru_local", "local"},
		{"PaddleOCR", "paddleocr", "paddleocr"}, {"PaddleOCR_Local", "paddleocr_local", "local"},
	} {
		p := manager.FindProvider(test.name)
		if p == nil || p.ModelDriver.Name() != test.driver || p.Class != test.class {
			t.Fatalf("%s: %#v", test.name, p)
		}
	}
	gitee := manager.FindProvider("GiteeAI")
	if gitee.URL["default"] != "https://api.moark.ai/v1" || gitee.URL["china"] != "https://api.moark.com/v1" || gitee.URL["deprecated"] != "https://ai.gitee.com/v1" {
		t.Fatal("Gitee regions", gitee.URL)
	}
	for _, typ := range []string{"chat", "embedding", "rerank", "ocr", "doc_parse"} {
		found := false
		for _, model := range gitee.Models {
			if model.ModelTypeMap[typ] {
				found = true
			}
		}
		if !found {
			t.Fatal("Gitee capability lost", typ)
		}
	}
	if manager.FindProvider("LongCat").URLSuffix.Models != "openai/v1/models" {
		t.Fatal("LongCat listing suffix")
	}
	xai := manager.FindProvider("xAI")
	if xai.URLSuffix.TTS != "tts" || xai.URLSuffix.ASR != "stt" {
		t.Fatal("xAI audio suffix")
	}
	voice, err := manager.GetModelByName("xAI", "eve")
	if err != nil || !voice.ModelTypeMap["tts"] {
		t.Fatal("xAI voice catalog", voice, err)
	}
}

func TestReplicateCatalogCapabilities(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	provider := manager.FindProvider("Replicate")
	if provider == nil || provider.ModelDriver.Name() != "replicate" || provider.Class != "replicate" {
		t.Fatalf("Replicate driver registration: %#v", provider)
	}
	want := map[string]string{
		"meta/llama-4-maverick-instruct": "chat",
		"meta/llama-4-scout-instruct":    "chat",
		"meta/meta-llama-3-70b-instruct": "chat",
		"meta/meta-llama-3-8b-instruct":  "chat",
		"replicate/all-mpnet-base-v2:b6b7585c9640cd7a9572c6e129c9549d79c9c31f0d3fdce7baac7c67ca38f305":                     "embedding",
		"ibm-granite/granite-embedding-278m-multilingual:1f76d42a05f120e12272746d5a2d86b525c13420773f795a4cbef9117d8685f1": "embedding",
	}
	listed, err := manager.ListModels("Replicate")
	if err != nil || len(listed) != len(want) {
		t.Fatalf("Replicate public catalog: %#v, %v", listed, err)
	}
	for _, row := range listed {
		name, ok := row["name"].(string)
		typ, known := want[name]
		if !ok || !known {
			t.Fatalf("unexpected catalog model: %#v", row)
		}
		model, err := manager.GetModelByName("Replicate", name)
		if err != nil || !slices.Equal(model.ModelTypes, []string{typ}) || !model.ModelTypeMap[typ] {
			t.Fatalf("catalog capability for %s: %#v, %v", name, model, err)
		}
		if url, _, err := manager.GetModelUrl("Replicate", name, "rerank"); err == nil || url != nil {
			t.Fatalf("catalog model %s advertised as reranker: %v, %v", name, url, err)
		}
		delete(want, name)
	}
	if len(want) != 0 {
		t.Fatalf("catalog models missing: %#v", want)
	}
	// Catalog retirement does not remove the explicit Replicate rerank driver.
	const retired = "yxzwayne/bge-reranker-v2-m3:7f7c6e9d18336e2cbf07d88e9362d881d2fe4d6a9854ec1260f115cabc106a8c"
	if model, err := manager.GetModelByName("Replicate", retired); err == nil || model != nil {
		t.Fatalf("retired reranker still advertised: %#v, %v", model, err)
	}
}

func TestSiliconFlowFourProCatalogModels(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		name           string
		tokens, output int
		vision         bool
	}{
		{"Pro/deepseek-ai/DeepSeek-V4-Pro", 1048576, 393216, false},
		{"Pro/deepseek-ai/DeepSeek-V4-Flash", 1048576, 393216, false},
		{"Pro/moonshotai/Kimi-K2.6", 262144, 65536, true},
		{"Pro/zai-org/GLM-5.1", 200000, 128000, false},
	} {
		model, err := manager.GetModelByName("SiliconFlow", test.name)
		if err != nil || model.MaxTokens != test.tokens || model.MaxOutput == nil || *model.MaxOutput != test.output || !model.ModelTypeMap["chat"] || model.ModelTypeMap["vision"] != test.vision {
			t.Fatalf("model %s: %v %v", test.name, model, err)
		}
	}
}

func TestCatalogDriverCanonicalNames(t *testing.T) {
	manager := newCatalogManager(t)
	for _, name := range []string{"OpenAI-API-Compatible", "Tongyi-Qianwen", "Avian", "BaiChuan", "BaiduYiyan", "Cohere", "Fish Audio", "GiteeAI", "Gemini", "Tencent Hunyuan", "Jiekou.AI", "LM-Studio", "LocalAI", "ModelScope", "NovitaAI", "NVIDIA", "Ollama", "SILICONFLOW", "VLLM", "Voyage AI", "Xinference", "XunFei Spark"} {
		provider := manager.FindProvider(name)
		if provider == nil || provider.Name != name || provider.ModelDriver == nil || provider.ModelDriver.Name() != name {
			t.Errorf("provider and its driver must both use %q", name)
		}
	}
}
