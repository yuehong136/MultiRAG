package service

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/entity/models"
)

func TestProviderConnectionProbeCancellation(t *testing.T) {
	for _, mode := range []string{"timeout", "cancel"} {
		t.Run(mode, func(t *testing.T) {
			received, closed := make(chan struct{}), make(chan struct{})
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				close(received)
				select {
				case <-r.Context().Done():
				case <-time.After(3 * time.Second):
					t.Error("request was not cancelled")
				}
				close(closed)
			}))
			defer server.Close()
			timeout, want := time.Second, context.Canceled
			if mode == "timeout" {
				timeout, want = 200*time.Millisecond, context.DeadlineExceeded
			}
			ctx, cancel := context.WithTimeout(context.Background(), timeout)
			defer cancel()
			if mode == "cancel" {
				go func() {
					select {
					case <-received:
						cancel()
					case <-ctx.Done():
					}
				}()
			}
			code, err := probeProviderConnection(ctx, &models.APIConfig{}, func(probe context.Context, config *models.APIConfig) error {
				if probe != config.Context {
					t.Fatal("connection probe lost its deadline scope")
				}
				req, err := http.NewRequestWithContext(probe, http.MethodGet, server.URL, nil)
				if err != nil {
					return err
				}
				resp, err := server.Client().Do(req)
				if resp != nil {
					resp.Body.Close()
				}
				if err != nil {
					return fmt.Errorf("sensitive %w", err)
				}
				return nil
			})
			if code == common.CodeSuccess || !errors.Is(err, want) || strings.Contains(err.Error(), "sensitive") {
				t.Fatalf("unexpected outcome: %v %v", code, err)
			}
			select {
			case <-closed:
			case <-time.After(time.Second):
				t.Fatal("outstanding connection")
			}
		})
	}
}
func TestProviderConnectionProbeResults(t *testing.T) {
	for _, tc := range []struct {
		issue error
		want  string
	}{
		{nil, ""}, {fmt.Errorf("private %w", models.ErrUnsupportedCapability), "unsupported"}, {errors.New("private"), "connection failed"}, {context.DeadlineExceeded, "timed out"},
	} {
		config := &models.APIConfig{}
		code, err := probeProviderConnection(context.Background(), config, func(probe context.Context, in *models.APIConfig) error {
			if probe != in.Context {
				t.Fatal("unexpected probe context")
			}
			deadline, ok := in.Context.Deadline()
			if !ok || time.Until(deadline) > 30*time.Second {
				t.Fatal("missing deadline")
			}
			return tc.issue
		})
		if config.Context.Err() == nil {
			t.Fatal("probe context not released")
		}
		if tc.issue == nil {
			if err != nil || code != common.CodeSuccess {
				t.Fatal("verification failed")
			}
		} else if code == common.CodeSuccess || err == nil || !strings.Contains(err.Error(), tc.want) || strings.Contains(err.Error(), "private") {
			t.Fatalf("unexpected verification failure %v", err)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, err := probeProviderConnection(ctx, &models.APIConfig{}, func(context.Context, *models.APIConfig) error { t.Fatal("cancelled request ran"); return nil })
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("got %v", err)
	}
}

func TestCompatibleDiscoveryRequestBoundaries(t *testing.T) {
	for _, raw := range []string{"https://example.invalid/v1", "http://127.0.0.1:9090/gateway", "http://[::1]/v2"} {
		if !validDiscoveryURL(raw, true) {
			t.Error("valid discovery URL refused", raw)
		}
	}
	for _, raw := range []string{"http://example.invalid", "https://[::]/", "http://localhost:8000/v1", "http://127.0.0.1:65536", "https://169.254.1.1", "https://224.0.0.1", "https://u:p@example.invalid", "https://example.invalid/path?q", "https://example.invalid#fragment", "https://example.invalid/%2e%2e", "https://example.invalid/./endpoint"} {
		if validDiscoveryURL(raw, true) {
			t.Error("invalid discovery URL accepted", raw)
		}
	}
	if !validDiscoveryURL("http://example.invalid", false) {
		t.Error("anonymous local endpoint refused")
	}
	p := &models.ProviderManager{Providers: []models.Provider{{Name: "OpenAI-API-Compatible"}, {Name: "VLLM"}}}
	service := NewModelProviderServiceWithCatalog(p, nil)
	input := []InstanceModelInfo{{Name: "Whisper-TTS"}, {Name: "Whisper-other", Types: []string{"chat"}, MaxTokens: new(int)}}
	selected, err := service.selectedModels("OpenAI-API-Compatible", CheckConnectionRequest{ModelInfo: input})
	if err != nil || len(selected) != 2 || selected[0].Types[0] != "speech2text" || selected[1].Types[0] != "chat" || selected[1].MaxTokens == nil || *selected[1].MaxTokens != 0 || len(input[0].Types) != 0 {
		t.Fatal("lost explicit model types, limit or request ownership", selected, err)
	}
	if _, err := service.selectedModels("VLLM", CheckConnectionRequest{ModelInfo: input}); err == nil {
		t.Error("expanded inference to unrelated provider")
	}
}

func TestHunyuanRegionalOverrides(t *testing.T) {
	manager, err := models.NewProviderManager("../../configs/models")
	if err != nil {
		t.Fatal(err)
	}
	provider := manager.FindProvider("Tencent Hunyuan")
	if provider == nil || len(provider.Models) != 35 || len(provider.URL) != 4 {
		t.Fatal("missing Hunyuan inventory")
	}
	for region, endpoint := range map[string]string{
		"default": "https://tokenhub.tencentmaas.com/v1", "default-backup": "https://tokenhub.tencentmaas.cn/v1",
		"intl": "https://tokenhub-intl.tencentmaas.com/v1", "intl-backup": "https://tokenhub-intl.tencentmaas.cn/v1",
	} {
		if provider.URL[region] != endpoint {
			t.Fatal("wrong regional endpoint", region)
		}
		for _, address := range []string{"", endpoint, "https://private.invalid/v1"} {
			if !validRegionalEndpoint(provider, &providerInstanceExtra{Region: region, BaseURL: address}) {
				t.Fatal("region or private endpoint rejected")
			}
		}
		for other, url := range provider.URL {
			if region != other && validRegionalEndpoint(provider, &providerInstanceExtra{Region: region, BaseURL: strings.ToUpper(url) + "/"}) {
				t.Fatal("accepted conflicting region")
			}
		}
	}
	if validRegionalEndpoint(provider, &providerInstanceExtra{Region: "unknown", BaseURL: "https://private.invalid/v1"}) {
		t.Fatal("unknown region")
	}
}

type remoteProbeFixture struct {
	*models.DummyModel
	catalog  []models.ListModelResponse
	listed   int
	embedded []string
}

func (d *remoteProbeFixture) ListModels(ctx context.Context, api *models.APIConfig) ([]models.ListModelResponse, error) {
	if ctx != api.Context {
		return nil, errors.New("lost model discovery context")
	}
	d.listed++
	return d.catalog, nil
}

func (d *remoteProbeFixture) Embed(ctx context.Context, name *string, text []string, api *models.APIConfig, _ *models.EmbeddingConfig, _ *common.ModelUsage) ([]models.EmbeddingData, error) {
	if name == nil || *name != api.ModelName || len(text) != 1 || text[0] != "test" || ctx != api.Context {
		return nil, errors.New("wrong embedding candidate")
	}
	d.embedded = append(d.embedded, *name)
	return []models.EmbeddingData{{Embedding: []float64{0.25}}}, nil
}

func TestProviderVerificationSkipsUnusableRemoteRows(t *testing.T) {
	driver := &remoteProbeFixture{DummyModel: models.NewDummyModel(nil, models.URLSuffix{}), catalog: []models.ListModelResponse{
		{Name: " "}, {Name: "unknown", ModelTypes: []string{"wrong"}}, {Name: "  bge-small  "}, {Name: "paid-chat", ModelTypes: []string{"chat"}},
	}}
	report, code, err := verifyProviderModel(t.Context(), driver, &models.APIConfig{}, "vllm", nil)
	if err != nil || code != common.CodeSuccess || report.ModelName != "bge-small" || report.ModelType != "embedding" || len(report.Results) != 1 || driver.listed != 1 || len(driver.embedded) != 1 || driver.embedded[0] != "bge-small" {
		t.Fatalf("unexpected implicit verification: %v %v %v %#v", report, code, err, driver)
	}
	if driver.catalog[2].Name != "  bge-small  " || driver.catalog[2].ModelTypes != nil {
		t.Fatal("mutated discovery response")
	}
	driver.catalog = driver.catalog[:2]
	if _, code, err = verifyProviderModel(t.Context(), driver, &models.APIConfig{}, "vllm", nil); err == nil || code == common.CodeSuccess || len(driver.embedded) != 1 {
		t.Fatal("unavailable remote rows were verified")
	}
	explicit := []InstanceModelInfo{{Name: "pinned", Types: []string{"embedding"}, MaxTokens: new(int)}}
	report, code, err = verifyProviderModel(t.Context(), driver, &models.APIConfig{}, "vllm", explicit)
	if err != nil || code != common.CodeSuccess || report.ModelName != "pinned" || driver.listed != 2 || len(driver.embedded) != 2 {
		t.Fatalf("explicit selection was lost: %v, %v", report, err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, _, err = verifyProviderModel(ctx, driver, &models.APIConfig{}, "vllm", nil); !errors.Is(err, context.Canceled) || driver.listed != 2 {
		t.Fatal("cancelled discovery reached provider")
	}
}
