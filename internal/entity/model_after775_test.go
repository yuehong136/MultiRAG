package entity

import (
	"multirag/internal/entity/models"
	"path/filepath"
	"testing"
)

func TestAfter775ProviderCatalogs(t *testing.T) {
	pm, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"PPIO", "TokenPony", "Groq", "TogetherAI", "ZHIPU-AI", "OpenRouter"} {
		t.Run(name, func(t *testing.T) {
			p := pm.FindProvider(name)
			if p == nil || p.ModelDriver.Name() == "dummy" {
				t.Fatal("provider missing", name)
			}
			if len(p.Models) == 0 {
				t.Fatal("models missing")
			}
			for _, m := range p.Models {
				if len(m.ModelTypeMap) == 0 {
					t.Fatal("capability map missing", m.Name)
				}
			}
			if name == "PPIO" && len(p.Models) != 25 {
				t.Fatal("full PPIO catalog footprint", len(p.Models))
			}
			if name == "PPIO" {
				for id, want := range map[string]string{"deepseek/deepseek-v4-flash": "chat", "qwen/qwen3-embedding-8b": "embedding", "qwen/qwen3-embedding-0.6b": "embedding", "baai/bge-m3": "embedding", "baai/bge-reranker-v2-m3": "rerank"} {
					m, err := pm.GetModelByName(name, id)
					if err != nil || !m.ModelTypeMap[want] || len(m.ModelTypeMap) != 1 {
						t.Errorf("PPIO: %s missing exact type %s", id, want)
					}
				}
			}
			if name == "TogetherAI" || name == "ZHIPU-AI" || name == "OpenRouter" || name == "Groq" {
				if _, ok := p.ModelDriver.(models.ASRDriver); !ok || p.URLSuffix.ASR != "audio/transcriptions" {
					t.Fatal("ASR contract missing")
				}
			} else {
				if _, ok := p.ModelDriver.(models.ASRDriver); ok {
					t.Fatal("future capability exposed")
				}
			}
		})
	}
}
