package task

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/ingestion/knowledge_compile"
	"multirag/internal/service"
)

func init() {
	kc.SetGroupResolver(compilerTemplates)
	kc.SetDepsResolver(compilerDependencies)
}

// Session templates are normalized to knowledge_graph for extraction. Check
// their saved kind before handing a semantic rechunk request to the compiler.
func validateSemanticRechunk(kind string, cfg map[string]any) error {
	if raw, ok := cfg["rechunk_rules"]; ok {
		if _, valid := raw.(string); !valid {
			return errors.New("semantic rechunk rules must be text")
		}
	}
	raw, exists := cfg["rechunk"]
	if !exists {
		return nil
	}
	enabled, ok := raw.(bool)
	if !ok {
		return errors.New("semantic rechunk must be a boolean")
	}
	if enabled {
		switch kind {
		case "knowledge_graph", "mind_map", "page_index", "timeline", "hypergraph", "list", "set":
		default:
			return errors.New("semantic rechunk requires a document structure template")
		}
	}
	return nil
}

func compilerTemplates(ctx context.Context, db *gorm.DB, tenant string, groups []string) ([]kc.Template, error) {
	rows, err := dao.CompilationTemplates(ctx, db, tenant, groups)
	if err != nil {
		return nil, err
	}
	templates := make([]kc.Template, 0, len(rows))
	var wiki, rechunk bool
	for _, row := range rows {
		savedKind := row["kind"].(string)
		kind := savedKind
		if kind == "session_graph" || kind == "session_essence" {
			kind = "knowledge_graph"
		}
		cfg := row
		if raw, nested := row["config"]; nested {
			var ok bool
			cfg, ok = raw.(map[string]any)
			if !ok || cfg == nil {
				return nil, errors.New("invalid compilation template config")
			}
			if declared, ok := cfg["kind"]; ok && declared != kind {
				return nil, errors.New("compilation template kind mismatch")
			}
			cfg["kind"] = kind
		}
		if err := validateSemanticRechunk(savedKind, cfg); err != nil {
			return nil, err
		}
		t := kc.Template{ID: row["id"].(string), ParserConfig: cfg}
		switch savedKind {
		case "tree", "raptor":
			t.Variant = kc.VariantRaptor
			if raw, exists := cfg["raptor"]; exists {
				settings, ok := raw.(map[string]any)
				if !ok {
					return nil, errors.New("invalid RAPTOR settings")
				}
				if raw, exists := settings["tree_order"]; exists {
					order, ok := raw.(float64)
					if !ok || order < 2 || order > 16 || order != float64(int(order)) {
						return nil, errors.New("invalid RAPTOR tree order")
					}
				}
				if settings["rechunk"] == true {
					if rechunk {
						return nil, errors.New("multiple rechunk templates")
					}
					rechunk = true
				}
			}
		case "mind_map", "mindmap":
			t.Variant = kc.VariantMindmap
		case "knowledge_graph", "session_graph", "session_essence", "page_index", "timeline", "hypergraph", "list", "set", "empty", "structure":
			t.Variant = kc.VariantStructure
		case "dataset_nav", "datasetnav":
			t.Variant = kc.VariantDatasetnav
		case "wiki":
			if wiki {
				return nil, errors.New("multiple wiki templates")
			}
			wiki = true
			t.Variant = kc.VariantWiki
		default:
			return nil, errors.New("unsupported compilation template")
		}
		templates = append(templates, t)
	}
	return templates, nil
}

func compilerDependencies(ctx context.Context, db *gorm.DB, tenant, llm, embedding string) (kc.Deps, error) {
	if err := ctx.Err(); err != nil {
		return kc.Deps{}, err
	}
	if db == nil {
		db = dao.DB
	}
	if db == nil || tenant == "" || strings.TrimSpace(llm) == "" || strings.TrimSpace(embedding) == "" {
		return kc.Deps{}, errors.New("compiler requires tenant, chat and embedding bindings")
	}
	deps := kc.Deps{TenantID: tenant, LLMMaxLength: kc.DefaultLLMContextLength}
	if scope, ok := kc.ScopeFromContext(ctx); ok {
		if tenant != scope.TenantID || embedding != scope.EmbeddingModel {
			return kc.Deps{}, errors.New("compiler scope mismatch")
		}
		deps.DatasetID = scope.DatasetID
		if scope.Variant == kc.VariantRaptor {
			lookup, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			chat, err := service.ResolveIngestionModel(lookup, db, tenant, llm)
			if err != nil {
				return kc.Deps{}, err
			}
			if configured, ok := chat.(interface{ ContextWindow() int }); ok && configured.ContextWindow() > 0 {
				deps.LLMMaxLength = configured.ContextWindow()
			}
		}
		history := knowledgecompile.NewHistory(db, scope)
		deps.WikiPages, deps.HistoricalKNN = history, history
	}
	deps.Chat = compilerChat{db: db, tenant: tenant, llm: llm}
	deps.Embed = &compilerEmbedder{db: db, tenant: tenant, embedding: embedding}
	return deps, nil
}

type compilerChat struct {
	db          *gorm.DB
	tenant, llm string
}

func (c compilerChat) Chat(ctx context.Context, req kc.ChatRequest) (*kc.ChatResponse, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if req.APIKey != "" || req.BaseURL != "" {
		return nil, errors.New("compiler credentials must come from a registered model")
	}
	target := kc.FirstNonEmpty(req.LLMID, c.llm)
	bound, err := service.ResolveIngestionModel(ctx, c.db, c.tenant, target)
	if err != nil {
		return nil, err
	}
	var opts []model.Option
	if req.Temperature != nil {
		opts = append(opts, model.WithTemperature(float32(*req.Temperature)))
	}
	// Registrations may use an opaque ID or a saved selector. Apply the
	// output budget only after authorization, leaving the context window intact.
	var name string
	if boundModel, ok := bound.(interface{ ModelName() string }); ok {
		name = strings.ToLower(boundModel.ModelName())
	}
	if strings.Contains(name, "qwen3") {
		opts = append(opts, models.WithThinking(models.RequiresQwen3Thinking(name)))
	}
	if strings.Contains(name, "deepseek-v4") {
		opts = append(opts, model.WithMaxTokens(32768), models.WithThinking(false))
	} else if req.MaxTokens != nil {
		opts = append(opts, model.WithMaxTokens(*req.MaxTokens))
	}
	// Navigation and some extraction calls have only a user prompt.
	messages := make([]*schema.Message, 0, 2)
	if strings.TrimSpace(req.SystemPrompt) != "" {
		messages = append(messages, schema.SystemMessage(req.SystemPrompt))
	}
	messages = append(messages, schema.UserMessage(req.UserPrompt))
	reply, err := bound.Generate(ctx, messages, opts...)
	if err != nil {
		return nil, err
	}
	if reply == nil || strings.TrimSpace(reply.Content) == "" {
		return nil, errors.New("empty compiler model response")
	}
	return &kc.ChatResponse{Content: reply.Content}, nil
}

type compilerEmbedder struct {
	db                *gorm.DB
	tenant, embedding string
	dimension         atomic.Int64
}

func (e *compilerEmbedder) Dimensions() int { return int(e.dimension.Load()) }
func (e *compilerEmbedder) Encode(ctx context.Context, texts []string) ([][]float32, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if len(texts) == 0 {
		return nil, nil
	}
	kb := entity.Knowledgebase{TenantID: e.tenant, EmbdID: e.embedding}
	if models.IsRegisteredModelID(e.embedding) {
		kb.TenantEmbdID = &e.embedding
	}
	bound, err := service.IngestionEmbeddingModel(ctx, e.db, &kb)
	if err != nil {
		return nil, err
	}
	var out [][]float32
	for i := 0; i < len(texts); i += 16 {
		batch := texts[i:min(i+16, len(texts))]
		vectors, _, err := encodeTexts(ctx, bound, batch)
		if err != nil {
			return nil, err
		}
		for _, v := range vectors {
			e.dimension.CompareAndSwap(0, int64(len(v)))
			if len(v) == 0 || e.Dimensions() != len(v) {
				return nil, fmt.Errorf("compiler embedding dimension mismatch: %d", len(v))
			}
			vec := make([]float32, len(v))
			for j, value := range v {
				if math.Abs(value) > math.MaxFloat32 {
					return nil, errors.New("compiler vector exceeds float32 range")
				}
				vec[j] = float32(value)
			}
			out = append(out, vec)
		}
	}
	return out, nil
}

// compilerRows is shared only by nodes of this execution. Pipeline outputs
// are untrusted, even if an earlier node successfully generated an artifact.
type compilerRows struct{ rows sync.Map }

func (c *compilerRows) record(row map[string]any) error {
	id, _ := row["id"].(string)
	if id == "" {
		return errors.New("compiler result missing identity")
	}
	data, err := json.Marshal(row)
	if err != nil {
		return err
	}
	if old, ok := c.rows.LoadOrStore(id, string(data)); ok && old != string(data) {
		return errors.New("conflicting compiled row")
	}
	return nil
}

func (c *compilerRows) row(row map[string]any, docID string) (map[string]any, error) {
	invalid := errors.New("unverified compiler output")
	if c == nil {
		return nil, invalid
	}
	id, _ := row["id"].(string)
	raw, ok := c.rows.Load(id)
	if !ok {
		return nil, invalid
	}
	var trusted map[string]any
	if err := json.Unmarshal([]byte(raw.(string)), &trusted); err != nil {
		return nil, err
	}
	if trusted["doc_id"] != docID || trusted["scope_kwd"] != "doc" || trusted["text"] != row["text"] || trusted["compile_kwd"] != row["compile_kwd"] {
		return nil, invalid
	}
	// Keep the issuing component's ID, parent, template, provenance and vector.
	// Downstream transforms can add tokens, never overwrite those fields.
	for _, key := range []string{"content_ltks", "content_sm_ltks", "title_tks", "title_sm_tks"} {
		if value, ok := row[key].(string); ok {
			trusted[key] = value
		}
	}
	trusted["available_int"] = 0
	return trusted, nil
}
