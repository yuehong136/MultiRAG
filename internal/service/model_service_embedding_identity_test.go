package service

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

func TestResolvedEmbeddingIdentityBedrock(t *testing.T) {
	const name = "amazon.titan-embed-text-v2:0"
	resolve := func(credentialRegion, override string) EmbeddingModelIdentity {
		t.Helper()
		key := fmt.Sprintf(`{"auth_mode":"access_key_secret","bedrock_region":%q,"bedrock_ak":"private-identity-key","bedrock_sk":"private-identity-secret"}`, credentialRegion)
		api := &models.APIConfig{APIKey: &key}
		if override != "" {
			api.Region = &override
		}
		identity, err := resolvedEmbeddingIdentity(models.NewBedrockModel(nil, models.URLSuffix{}), "Bedrock", name, "", "default", api)
		if err != nil {
			t.Fatal("Bedrock service identity failed", err)
		}
		raw, err := json.Marshal(identity)
		if err != nil || strings.Contains(string(raw), "private-identity") || strings.Contains(string(raw), "bedrock_ak") || strings.Contains(string(raw), "bedrock_sk") {
			t.Fatal("serialized identity exposed credential material")
		}
		return identity
	}
	east, west := resolve("us-east-1", ""), resolve("eu-west-1", "")
	if east == west || east.Provider != "bedrock" || east.Model != name || east.Region != "us-east-1" || west.Region != "eu-west-1" || east.Endpoint != "https://bedrock-runtime.us-east-1.amazonaws.com/model/amazon.titan-embed-text-v2:0/invoke" || west.Endpoint != "https://bedrock-runtime.eu-west-1.amazonaws.com/model/amazon.titan-embed-text-v2:0/invoke" {
		t.Fatal("effective regions or endpoints collapsed", east, west)
	}
	if resolve("us-east-1", "eu-west-1") != west || resolve("us-east-1", "default") != east {
		t.Fatal("service identity ignored effective API region")
	}
	for _, endpoint := range []string{
		"https://user:private-identity-secret@example.invalid/embedding",
		"https://example.invalid/embedding?token=private-identity-secret",
		"https://example.invalid/embedding#private-identity-secret",
	} {
		identity, err := resolvedEmbeddingIdentity(models.NewDummyModel(nil, models.URLSuffix{}), "OpenAI", "m", endpoint, "default", nil)
		if err == nil || identity != (EmbeddingModelIdentity{}) || strings.Contains(err.Error(), "private-identity") {
			t.Fatal("unsafe identity endpoint was not rejected privately")
		}
	}
}

func TestAIMLAPIInstanceEndpointIsEmbeddingIdentity(t *testing.T) {
	const official = "https://api.aimlapi.com/v1"
	provider := &models.Provider{Name: models.AIMLAPIProvider, URL: map[string]string{"default": official}}
	model := &models.Model{Name: "embedding", ModelTypes: []string{"embedding"}}
	svc := &ModelProviderService{}
	for _, tc := range []struct{ name, operator, address, want string }{
		{"official", "", "", official},
		{"operator", "https://models.invalid/proxy/", "", "https://models.invalid/proxy/v1"},
		{"explicit official", "https://models.invalid/proxy", official, official},
		{"explicit private", "https://models.invalid", "https://edge.invalid/proxy/v1/", "https://edge.invalid/proxy/v1"},
		{"insecure operator", "http://models.invalid", "", ""},
		{"malformed operator", "https://auth@models.invalid", "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("AIMLAPI_API_URL", tc.operator)
			raw, err := EncodeProviderInstanceExtra("", tc.address)
			if err != nil {
				t.Fatal(err)
			}
			instance := &entity.TenantModelInstance{Status: "active", APIKey: "test-only", Extra: raw}
			var identity EmbeddingModelIdentity
			driver, _, cfg, err := svc.getModelConfigFromProviderInstance(t.Context(), provider, instance, model.Name, model, entity.ModelTypeEmbedding, &identity)
			typ := "embedding"
			numeric := &entity.TenantLLM{Status: "1", ModelType: &typ, APIBase: &tc.address, APIKey: &instance.APIKey}
			var oldIdentity EmbeddingModelIdentity
			oldDriver, _, _, oldErr := svc.bindLegacyModelConfig(t.Context(), model.Name, entity.ModelTypeEmbedding, provider, numeric, &oldIdentity)
			if tc.want == "" {
				if oldErr == nil || oldDriver != nil || oldIdentity.Endpoint != "" {
					t.Fatal("unsafe operator endpoint reached the numeric model driver")
				}
				if err == nil || driver != nil || identity.Endpoint != "" {
					t.Fatal("unsafe operator endpoint reached the driver")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if oldErr != nil {
				t.Fatal(oldErr)
			}
			if oldDriver.(*models.AIMLAPIModel).BaseURL["default"] != tc.want || oldIdentity != identity {
				t.Fatalf("numeric and registered model endpoints disagree: %+v, %+v", oldIdentity, identity)
			}
			got := driver.(*models.AIMLAPIModel).BaseURL["default"]
			if got != tc.want || identity.Endpoint != got || identity.Region != "default" || cfg.Context != t.Context() {
				t.Fatalf("driver %q, identity %+v, want endpoint %q with caller context", got, identity, tc.want)
			}
			if provider.URL["default"] != official {
				t.Fatal("overwrote the shared provider URL")
			}
		})
	}
}
