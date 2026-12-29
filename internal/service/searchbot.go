package service

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"math"

	"strconv"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

var (
	ErrSearchbotArgument       = errors.New("invalid related questions request")
	ErrSearchbotAccessDenied   = errors.New("search app is not accessible")
	errSearchbotBindingMissing = errors.New("selected chat model is unavailable")
)

// SearchbotService generates suggestions using the authorized search tenant's model.
type SearchbotService struct {
	provider   *ModelProviderService
	loadSearch func(context.Context, string, string) (*entity.Search, error)
	loadTenant func(context.Context, string) (*entity.Tenant, error)
	loadLegacy func(context.Context, string, int64) (*entity.TenantLLM, error)
	bindModel  func(context.Context, string, any) (*models.ChatModel, error)
	loadPrompt func(string) (string, error)
}

func NewSearchbotService(provider *ModelProviderService) *SearchbotService {
	s := &SearchbotService{provider: provider, loadSearch: readableSearch, loadTenant: searchbotTenant, loadLegacy: searchbotLegacy, loadPrompt: LoadPrompt}
	s.bindModel = s.chatModel
	return s
}

// readableSearch never reads an inaccessible search configuration into the caller.
func readableSearch(ctx context.Context, userID, searchID string) (*entity.Search, error) {
	if ctx == nil || strings.TrimSpace(userID) == "" || searchID == "" || searchID != strings.TrimSpace(searchID) || len(searchID) > 128 {
		return nil, ErrSearchbotArgument
	}
	if dao.DB == nil {
		return nil, errors.New("search database is unavailable")
	}
	db := dao.DB.WithContext(ctx)
	memberships := db.Model(&entity.UserTenant{}).Select("tenant_id").
		Where("user_id = ? AND status = ? AND role IN ?", userID, "1", []string{"owner", "admin", "normal"})
	// Read the authorized row and the exact numeric model selector together.
	// A generic JSONMap scan would round persisted IDs larger than 2^53.
	var search entity.Search
	var raw []byte
	err := db.Model(&entity.Search{}).Select("id, tenant_id, created_by, search_config").Where("id = ? AND status = ?", searchID, "1").
		Where("tenant_id IN (?)", memberships).
		Where("EXISTS (SELECT 1 FROM t_ai_users AS owner_user WHERE owner_user.id = t_ai_search.tenant_id AND owner_user.status = ?)", "1").
		Where("EXISTS (SELECT 1 FROM t_ai_tenants AS owner_tenant WHERE owner_tenant.id = t_ai_search.tenant_id AND owner_tenant.status = ?)", "1").Row().Scan(&search.ID, &search.TenantID, &search.CreatedBy, &raw)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, ErrSearchbotAccessDenied
	}
	if err != nil {
		return nil, err
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if err := decoder.Decode(&search.SearchConfig); err != nil || search.SearchConfig == nil {
		return nil, fmt.Errorf("%w: %w", ErrRetrievalArgument, ErrInvalidSearchID)
	}
	return &search, nil
}

func searchbotTenant(ctx context.Context, tenantID string) (*entity.Tenant, error) {
	if dao.DB == nil {
		return nil, errors.New("model database is unavailable")
	}
	var tenant entity.Tenant
	err := dao.DB.WithContext(ctx).Where("id = ? AND status = ?", tenantID, "1").
		Where("EXISTS (SELECT 1 FROM t_ai_users AS owner_user WHERE owner_user.id = t_ai_tenants.id AND owner_user.status = ?)", "1").First(&tenant).Error
	return &tenant, err
}

func searchbotLegacy(ctx context.Context, tenantID string, id int64) (*entity.TenantLLM, error) {
	if dao.DB == nil {
		return nil, errors.New("model database is unavailable")
	}
	var model entity.TenantLLM
	err := dao.DB.WithContext(ctx).Where("id = ? AND tenant_id = ? AND status = ?", id, tenantID, "1").First(&model).Error
	return &model, err
}

// chatModel preserves positive numeric legacy identities rather than rebinding by name.
func (s *SearchbotService) chatModel(ctx context.Context, tenantID string, selector any) (*models.ChatModel, error) {
	if ctx == nil || strings.TrimSpace(tenantID) == "" {
		return nil, ErrSearchbotArgument
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	reference, err := searchbotSelector(selector)
	if err != nil {
		return nil, err
	}
	// Every selector, including an explicit legacy ID, requires a live owner.
	tenant, err := s.loadTenant(ctx, tenantID)
	if err != nil {
		return nil, err
	}
	if tenant == nil || tenant.ID != tenantID || tenant.Status == nil || *tenant.Status != "1" {
		return nil, errors.New("chat model owner is unavailable")
	}
	if reference == "" {
		if tenant.TenantLLMID != nil {
			reference, err = searchbotSelector(*tenant.TenantLLMID)
		} else {
			reference, err = searchbotSelector(tenant.LLMID)
		}
		if err != nil || reference == "" {
			return nil, errors.New("default chat model is unavailable")
		}
	}
	if s.provider == nil {
		return nil, errors.New("model providers are unavailable")
	}
	if models.IsRegisteredModelID(reference) {
		model, err := s.provider.GetChatModelByIDWithContext(ctx, tenantID, reference)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, errSearchbotBindingMissing
		}
		return model, err
	}
	if id, err := strconv.ParseInt(reference, 10, 64); err == nil {
		row, err := s.loadLegacy(ctx, tenantID, id)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, errSearchbotBindingMissing
		}
		if err != nil {
			return nil, errors.New("selected chat model is unavailable")
		}
		return s.legacyChatModel(ctx, tenantID, id, row)
	}
	model, err := s.provider.GetChatModel(ctx, tenantID, reference)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return model, nil
}

func (s *SearchbotService) legacyChatModel(ctx context.Context, tenantID string, id int64, row *entity.TenantLLM) (*models.ChatModel, error) {
	if id <= 0 || row == nil || row.ID != id || row.TenantID != tenantID || row.Status != "1" || row.ModelType == nil || !modelTypeMatches(*row.ModelType, entity.ModelTypeChat) || row.LLMName == nil || strings.TrimSpace(*row.LLMName) == "" {
		return nil, errors.New("selected chat model is unavailable")
	}
	if s.provider == nil || s.provider.providerManager == nil {
		return nil, errors.New("model providers are unavailable")
	}
	provider := s.provider.providerManager.FindProvider(row.LLMFactory)
	if provider == nil || row.APIKey == nil || strings.TrimSpace(*row.APIKey) == "" || row.MaxTokens < 0 {
		return nil, errors.New("selected chat model configuration is unavailable")
	}
	urls := make(map[string]string, len(provider.URL))
	for region, endpoint := range provider.URL {
		urls[region] = endpoint
	}
	if row.APIBase != nil && strings.TrimSpace(*row.APIBase) != "" {
		urls = map[string]string{"default": *row.APIBase}
	}
	if strings.TrimSpace(urls["default"]) == "" && !strings.EqualFold(provider.Name, "Bedrock") {
		return nil, errors.New("selected chat model endpoint is unavailable")
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	var factory models.DriverFactory = models.NewModelFactory()
	if s.provider.driverFactory != nil {
		factory = s.provider.driverFactory
	}
	driver, err := factory.CreateModelDriver(provider.Name, urls, provider.URLSuffix)
	if err != nil {
		return nil, err
	}
	name, err := dao.NumericModelName(ctx, dao.DB, s.provider.providerManager, row)
	if err != nil {
		return nil, err
	}
	key := *row.APIKey
	bound := models.NewChatModel(driver, &name, &models.APIConfig{APIKey: &key, Context: ctx})
	maxTokens := int(row.MaxTokens)
	bound.ModelConfig.MaxTokens = &maxTokens
	if definition, err := s.provider.providerManager.GetModelByName(provider.Name, name); err == nil {
		applyModelChatDefaults(definition, &bound.ModelConfig)
	}
	return bound, nil
}

func searchbotSelector(value any) (string, error) {
	if value == nil {
		return "", nil
	}
	var reference string
	switch v := value.(type) {
	case string:
		reference = v
	case json.Number:
		reference = string(v)
	case int:
		reference = strconv.Itoa(v)
	case int64:
		reference = strconv.FormatInt(v, 10)
	case float64:
		if math.IsNaN(v) || math.IsInf(v, 0) || math.Trunc(v) != v || v >= 1<<53 {
			return "", ErrSearchbotArgument
		}
		reference = strconv.FormatFloat(v, 'f', -1, 64)
	default:
		return "", ErrSearchbotArgument
	}
	if reference == "" {
		return "", nil
	}
	if reference != strings.TrimSpace(reference) || len(reference) > 512 {
		return "", ErrSearchbotArgument
	}
	if id, ok := RegisteredSelector(reference); ok {
		if _, text := value.(string); !text {
			return "", ErrSearchbotArgument
		}
		return id, nil
	}
	if id, err := strconv.ParseInt(reference, 10, 64); err == nil {
		if id <= 0 {
			return "", ErrSearchbotArgument
		}
		return strconv.FormatInt(id, 10), nil
	}
	if _, _, _, err := splitModelInstance(reference); err != nil {
		return "", ErrSearchbotArgument
	}
	return reference, nil
}
