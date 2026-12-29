package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"reflect"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/entity/models"

	"multirag/internal/common"
)

type searchbotTestDriver struct {
	models.ModelDriver
	chat func(string, *models.APIConfig, []models.Message, *models.ChatConfig) (*models.ChatResponse, error)
}

func (d *searchbotTestDriver) ChatWithMessages(ctx context.Context, name string, messages []models.Message, api *models.APIConfig, config *models.ChatConfig, _ *common.ModelUsage) (*models.ChatResponse, error) {
	return d.chat(name, api, messages, config)
}

type searchbotTestFactory struct {
	driver models.ModelDriver
	calls  int
	name   string
	urls   map[string]string
}

func (f *searchbotTestFactory) CreateModelDriver(name string, urls map[string]string, _ models.URLSuffix) (models.ModelDriver, error) {
	f.calls++
	f.name, f.urls = name, urls
	return f.driver, nil
}

func TestSearchbotSelector(t *testing.T) {
	for _, test := range []struct {
		input any
		want  string
	}{
		{nil, ""}, {"", ""}, {"42", "42"}, {float64(42), "42"}, {json.Number("42"), "42"}, {int64(42), "42"},
		{"model@instance@OpenAI", "model@instance@OpenAI"}, {"model@OpenAI", "model@OpenAI"},
	} {
		got, err := searchbotSelector(test.input)
		if err != nil || got != test.want {
			t.Errorf("selector(%v) = %q, %v", test.input, got, err)
		}
	}
	for _, input := range []any{"0", "-1", " 42", "model", true, []any{}, 0.0, 1.5, math.Inf(1), math.NaN(), float64(1 << 53), json.Number("1.5")} {
		if _, err := searchbotSelector(input); !errors.Is(err, ErrSearchbotArgument) {
			t.Errorf("invalid selector %v accepted: %v", input, err)
		}
	}
}

func TestSearchbotGenerationRejectsBeforeModel(t *testing.T) {
	for _, setting := range []any{nil, false, []any{}, map[string]any{"temperature": -0.1}, map[string]any{"temperature": "0"}, map[string]any{"top_p": 2}, map[string]any{"max_tokens": -1}, map[string]any{"thinking": "false"}, map[string]any{"stop": 0}, map[string]any{"temperature": math.NaN()}, map[string]any{"frequency_penalty": -2.1}, map[string]any{"presence_penalty": 2.1}, map[string]any{"temperature_enabled": 0}, map[string]any{"top_p_enabled": nil}, map[string]any{"presence_penalty_enabled": "false"}} {
		s := NewSearchbotService(nil)
		s.loadSearch = func(context.Context, string, string) (*entity.Search, error) {
			return &entity.Search{TenantID: "owner", SearchConfig: entity.JSONMap{"llm_setting": setting}}, nil
		}
		calls := 0
		s.bindModel = func(context.Context, string, any) (*models.ChatModel, error) { calls++; return nil, nil }
		if _, err := s.GenerateRelatedQuestions(context.Background(), "member", "question", "search"); !errors.Is(err, ErrSearchbotArgument) || calls != 0 {
			t.Fatalf("invalid setting %v: err=%v model calls=%d", setting, err, calls)
		}
	}
}

func TestSearchbotExplicitNullModelDoesNotUseDefault(t *testing.T) {
	for _, config := range []entity.JSONMap{nil, {"chat_id": nil}} {
		s := NewSearchbotService(nil)
		s.loadSearch = func(context.Context, string, string) (*entity.Search, error) {
			return &entity.Search{TenantID: "owner", SearchConfig: config}, nil
		}
		calls := 0
		s.bindModel = func(context.Context, string, any) (*models.ChatModel, error) {
			calls++
			return nil, nil
		}
		if _, err := s.GenerateRelatedQuestions(context.Background(), "member", "question", "search"); !errors.Is(err, ErrSearchbotArgument) || calls != 0 {
			t.Fatalf("null search configuration used default model: error=%v calls=%d", err, calls)
		}
	}
}

func TestSearchbotRelatedQuestionsTenantAndZeroConfig(t *testing.T) {
	ctx := context.WithValue(context.Background(), struct{}{}, "request")
	s := NewSearchbotService(nil)
	settings := map[string]any{"temperature": 0.0, "top_p": 0.0, "max_tokens": 0, "thinking": false, "parameter": true}
	s.loadSearch = func(got context.Context, user, id string) (*entity.Search, error) {
		if got != ctx || user != "member" || id != "search" {
			t.Fatal("wrong authorization request")
		}
		return &entity.Search{TenantID: "owner", SearchConfig: entity.JSONMap{"chat_id": float64(42), "llm_setting": settings}}, nil
	}
	s.loadPrompt = func(name string) (string, error) {
		if name != "related_question" {
			t.Fatal(name)
		}
		return "shared prompt", nil
	}
	driver := &searchbotTestDriver{chat: func(name string, api *models.APIConfig, messages []models.Message, cfg *models.ChatConfig) (*models.ChatResponse, error) {
		if name != "selected" || api.Context != ctx || cfg.Temperature == nil || *cfg.Temperature != 0 || cfg.TopP == nil || *cfg.TopP != 0 || cfg.FrequencyPenalty == nil || *cfg.FrequencyPenalty != 0.7 || cfg.PresencePenalty == nil || *cfg.PresencePenalty != 0.4 || cfg.MaxTokens == nil || *cfg.MaxTokens != 0 || cfg.Thinking == nil || *cfg.Thinking {
			t.Fatal("tenant/model/request context or explicit zero configuration lost")
		}
		if len(messages) != 2 || messages[0].Content != "shared prompt" || messages[1].Content != "\nKeywords: question\nRelated search terms:\n    " {
			t.Fatal("wrong messages")
		}
		answer := "<think>\n1. private reasoning\n</think>\n1. first\n10. tenth\nno list"
		return &models.ChatResponse{Answer: &answer}, nil
	}}
	name := "selected"
	originalAPI := &models.APIConfig{Context: context.Background()}
	bound := models.NewChatModel(driver, &name, originalAPI)
	s.bindModel = func(_ context.Context, tenant string, selector any) (*models.ChatModel, error) {
		if tenant != "owner" || selector != "42" {
			t.Fatal("authorized tenant or numeric selector lost")
		}
		return bound, nil
	}
	got, err := s.GenerateRelatedQuestions(ctx, "member", "question", "search")
	if err != nil || !reflect.DeepEqual(got, []string{"first", "tenth"}) {
		t.Fatalf("questions=%v error=%v", got, err)
	}
	if bound.APIConfig != originalAPI || bound.APIConfig.Context == ctx || settings["parameter"] != true {
		t.Fatal("shared binding or config mutated")
	}
}

func TestSearchbotRejectsWithoutModel(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	for _, test := range []struct {
		ctx                    context.Context
		user, question, search string
		want                   error
	}{
		{context.Background(), "user", " ", "search", ErrSearchbotArgument},
		{context.Background(), "", "question", "search", ErrSearchbotArgument},
		{context.Background(), "user", "question", " search", ErrSearchbotArgument},
		{ctx, "user", "question", "search", context.Canceled},
		{context.Background(), "user", "question", "foreign", ErrSearchbotAccessDenied},
	} {
		s := NewSearchbotService(nil)
		modelCalls := 0
		s.loadSearch = func(context.Context, string, string) (*entity.Search, error) { return nil, ErrSearchbotAccessDenied }
		s.bindModel = func(context.Context, string, any) (*models.ChatModel, error) { modelCalls++; return nil, nil }
		if _, err := s.GenerateRelatedQuestions(test.ctx, test.user, test.question, test.search); !errors.Is(err, test.want) || modelCalls != 0 {
			t.Fatalf("err=%v calls=%d want=%v", err, modelCalls, test.want)
		}
	}
}

func TestSearchbotNumericIdentityAndDefaults(t *testing.T) {
	id, modelName, kind, key, base := int64(42), "same-name", "chat", "private-key", "https://owned.invalid/v1"
	factory := &searchbotTestFactory{driver: &searchbotTestDriver{}}
	catalog := &models.ProviderManager{Providers: []models.Provider{{Name: "OpenAI", URL: map[string]string{"default": "https://catalog.invalid/v1"}}}}
	s := NewSearchbotService(NewModelProviderServiceWithCatalog(catalog, factory))
	s.loadTenant = func(context.Context, string) (*entity.Tenant, error) {
		active := "1"
		return &entity.Tenant{ID: "owner", Status: &active, TenantLLMID: new(fmt.Sprint(id)), LLMID: "wrong@instance@OpenAI"}, nil
	}
	row := &entity.TenantLLM{ID: id, TenantID: "owner", Status: "1", LLMFactory: "OpenAI", LLMName: &modelName, ModelType: &kind, APIKey: &key, APIBase: &base, MaxTokens: 0}
	s.loadLegacy = func(_ context.Context, tenant string, gotID int64) (*entity.TenantLLM, error) {
		if tenant != "owner" || gotID != id {
			t.Fatal("wrong numeric query")
		}
		return row, nil
	}
	bound, err := s.chatModel(context.Background(), "owner", nil)
	if err != nil || bound == nil || *bound.ModelName != modelName || *bound.APIConfig.APIKey != key || bound.ModelConfig.MaxTokens == nil || *bound.ModelConfig.MaxTokens != 0 || factory.calls != 1 || factory.urls["default"] != base {
		t.Fatalf("numeric binding err=%v calls=%d", err, factory.calls)
	}
	if catalog.Providers[0].URL["default"] != "https://catalog.invalid/v1" {
		t.Fatal("catalog mutated")
	}
	for _, mutate := range []func(*entity.TenantLLM){func(r *entity.TenantLLM) { r.TenantID = "foreign" }, func(r *entity.TenantLLM) { r.Status = "0" }, func(r *entity.TenantLLM) { v := "embedding"; r.ModelType = &v }, func(r *entity.TenantLLM) { r.ID = 43 }} {
		bad := *row
		mutate(&bad)
		s.loadLegacy = func(context.Context, string, int64) (*entity.TenantLLM, error) { return &bad, nil }
		if _, err := s.chatModel(context.Background(), "owner", "42"); err == nil || factory.calls != 1 {
			t.Fatalf("bad numeric row bound: err=%v calls=%d", err, factory.calls)
		}
	}
}

func TestSearchbotCancellationAfterDriver(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	s := NewSearchbotService(nil)
	s.loadPrompt = func(string) (string, error) { return "prompt", nil }
	name := "model"
	driver := &searchbotTestDriver{chat: func(_ string, api *models.APIConfig, _ []models.Message, _ *models.ChatConfig) (*models.ChatResponse, error) {
		if api.Context != ctx {
			t.Fatal("cancellation context lost")
		}
		cancel()
		answer := "1. late answer"
		return &models.ChatResponse{Answer: &answer}, nil
	}}
	s.bindModel = func(context.Context, string, any) (*models.ChatModel, error) {
		return models.NewChatModel(driver, &name, nil), nil
	}
	if _, err := s.GenerateRelatedQuestions(ctx, "owner", "question", ""); !errors.Is(err, context.Canceled) {
		t.Fatalf("late response accepted: %v", err)
	}
}

func TestSearchbotEverySelectorRequiresActiveOwner(t *testing.T) {
	for _, selector := range []any{"42", "same-name@default@OpenAI"} {
		for _, tenant := range []*entity.Tenant{nil, {ID: "owner"}, {ID: "foreign"}} {
			factory := &searchbotTestFactory{driver: &searchbotTestDriver{}}
			s := NewSearchbotService(NewModelProviderServiceWithCatalog(&models.ProviderManager{}, factory))
			s.loadTenant = func(context.Context, string) (*entity.Tenant, error) { return tenant, nil }
			s.loadLegacy = func(context.Context, string, int64) (*entity.TenantLLM, error) {
				t.Fatal("inactive owner reached legacy model query")
				return nil, nil
			}
			if _, err := s.chatModel(context.Background(), "owner", selector); err == nil || factory.calls != 0 {
				t.Fatal("inactive owner constructed a provider")
			}
		}
	}
}

func TestMindMapStreamOnlyReplacesRemovedBindings(t *testing.T) {
	db := setupChatRESTUpdateServiceTestDB(t)
	if err := db.AutoMigrate(&entity.TenantLLM{}); err != nil {
		t.Fatal(err)
	}
	const owner = "user-1"
	const missing = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	const foreign = "1234567890abcdef1234567890abcdef"
	if err := db.Model(&entity.TenantModelProvider{}).Where("id = ?", "provider").Update("tenant_id", "other").Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.TenantLLM{ID: 7, TenantID: "other", Status: "1", LLMFactory: "OpenAI"}).Error; err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name     string
		selector any
		ok       bool
	}{
		{"removed", missing, true},
		{"missing-owner", missing, false},
		{"removed-prefixed", "model:" + missing, true},
		{"removed-numeric", 8, true},
		{"foreign", foreign, false},
		{"foreign-numeric", 7, false},
		{"malformed", -1, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := NewSearchbotService(NewModelProviderService())
			s.loadTenant = func(_ context.Context, tenant string) (*entity.Tenant, error) {
				if tc.name == "missing-owner" {
					return nil, gorm.ErrRecordNotFound
				}
				return &entity.Tenant{ID: tenant, Status: new("1")}, nil
			}
			driver := &answerTestDriver{deltas: []answerTestDelta{{"# To", "hidden"}, {"pic", ""}}}
			defaults := 0
			s.bindModel = func(ctx context.Context, tenant string, selector any) (*models.ChatModel, error) {
				if tenant != owner {
					t.Fatal("wrong model owner")
				}
				if selector != nil {
					return s.chatModel(ctx, tenant, selector)
				}
				defaults++
				return models.NewChatModel(driver, new("default"), &models.APIConfig{}), nil
			}
			var answer string
			err := s.StreamMindMap(t.Context(), owner, tc.selector, []models.Message{{Role: "user", Content: "Output:"}}, func(text string) error {
				answer += text
				return nil
			})
			if tc.ok {
				if err != nil || answer != "# Topic" || defaults != 1 || driver.consumed != 2 {
					t.Fatalf("expected one default stream, got %q, defaults=%d, err=%v", answer, defaults, err)
				}
			} else if err == nil || defaults != 0 || answer != "" || driver.consumed != 0 {
				t.Fatalf("invalid binding reached a model: defaults=%d err=%v", defaults, err)
			}
		})
	}
}

func TestMindMapStreamDoesNotRetryProviderOrCancellation(t *testing.T) {
	failure := errors.New("provider unavailable")
	for _, phase := range []string{"binding", "stream", "cancelled", "sender"} {
		t.Run(phase, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			driver := &answerTestDriver{deltas: []answerTestDelta{{"part", ""}, {"ial", ""}}}
			if phase == "stream" {
				driver.failure = failure
			}
			calls := 0
			s := NewSearchbotService(nil)
			s.bindModel = func(context.Context, string, any) (*models.ChatModel, error) {
				calls++
				if phase == "binding" {
					return nil, failure
				}
				return models.NewChatModel(driver, new("saved"), &models.APIConfig{}), nil
			}
			err := s.StreamMindMap(ctx, "owner", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", []models.Message{{Role: "user", Content: "Output:"}}, func(string) error {
				if phase == "cancelled" {
					cancel()
				}
				if phase == "sender" {
					return failure
				}
				return nil
			})
			want := failure
			if phase == "cancelled" {
				want = context.Canceled
			}
			if !errors.Is(err, want) || calls != 1 {
				t.Fatalf("err=%v calls=%d", err, calls)
			}
		})
	}
}
