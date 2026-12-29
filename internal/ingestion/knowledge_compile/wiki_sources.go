package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"slices"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/ingestion/component/knowledge_compiler/wiki"
	"multirag/internal/utility"
)

// CompilerChoice is an authorized document override or a visible canvas node.
// A document can have ordered group defaults, but each node selects one source.
type CompilerChoice struct {
	kc.Selector
	Pipeline, Permission, Model string
}

func documentPipeline(doc entity.Document, kb entity.Knowledgebase) string {
	for _, id := range []*string{doc.PipelineID, kb.PipelineID} {
		if id != nil && strings.TrimSpace(*id) != "" {
			return strings.TrimSpace(*id)
		}
	}
	return ""
}

func documentGroups(doc entity.Document) []string {
	raw := doc.ParserConfig["compilation_template_group_id"]
	var ids []string
	add := func(id string) {
		id = strings.TrimSpace(id)
		if id != "" && !slices.Contains(ids, id) {
			ids = append(ids, id)
		}
	}
	switch v := raw.(type) {
	case string:
		add(v)
	case []string:
		for _, id := range v {
			add(id)
		}
	case []any:
		for _, item := range v {
			if id, ok := item.(string); ok {
				add(id)
			}
		}
	}
	return ids
}

func sourceQuery(db *gorm.DB, lock bool) *gorm.DB {
	if lock {
		return db.Clauses(clause.Locking{Strength: "SHARE"})
	}
	return db
}

// CompilerChoices is shared by preview and execution. It never opens a
// private canvas for another user or guesses the intent of an invalid node.
func CompilerChoices(db *gorm.DB, kb entity.Knowledgebase, user string, docs map[string]entity.Document, lock bool) (map[string][]CompilerChoice, error) {
	result := map[string][]CompilerChoice{}
	ids := map[string]bool{}
	for _, doc := range docs {
		if id := documentPipeline(doc, kb); id != "" {
			ids[id] = true
		}
	}
	type flow struct {
		permission string
		nodes      map[string]any
	}
	flows := map[string]flow{}
	if len(ids) > 0 {
		var canvases []entity.UserCanvas
		query := sourceQuery(db, lock).Select("id", "permission", "dsl").Where("user_id=? AND canvas_category=? AND id IN ?", kb.TenantID, "dataflow_canvas", slices.Sorted(maps.Keys(ids)))
		if user != kb.TenantID {
			query = query.Where("permission=?", "team")
		}
		if err := query.Order("id").Find(&canvases).Error; err != nil {
			return nil, err
		}
		for _, canvas := range canvases {
			dsl := map[string]any(canvas.DSL)
			if wrapped, ok := dsl["dsl"].(map[string]any); ok {
				dsl = wrapped
			}
			if kc.ValidateCanvasSelectors(dsl, false) != nil {
				continue
			}
			nodes, _ := dsl["components"].(map[string]any)
			flows[canvas.ID] = flow{canvas.Permission, nodes}
		}
	}
	for id, doc := range docs {
		if doc.Run == nil || *doc.Run != string(entity.TaskStatusDone) {
			continue
		}
		result[id] = nil
		for _, group := range documentGroups(doc) {
			result[id] = append(result[id], CompilerChoice{Selector: kc.Selector{GroupID: group}})
		}
		pipeline := documentPipeline(doc, kb)
		active := flows[pipeline]
		for _, key := range slices.Sorted(maps.Keys(active.nodes)) {
			node, _ := active.nodes[key].(map[string]any)
			obj, _ := node["obj"].(map[string]any)
			if !strings.EqualFold(strings.TrimSpace(text(obj, "component_name")), "Compiler") {
				continue
			}
			params, _ := obj["params"].(map[string]any)
			selected, err := kc.ParseSelector(params, true)
			if err != nil {
				continue
			}
			model := params["llm_id"]
			if raw, exists := doc.ParserConfig[key]; exists {
				override, ok := raw.(map[string]any)
				if !ok {
					continue
				}
				replacement, err := kc.ParseSelector(override, false)
				if err != nil {
					continue
				}
				if replacement != (kc.Selector{}) {
					selected = replacement
				}
				if value, ok := override["llm_id"]; ok {
					model = value
				}
			}
			name, valid := model.(string)
			if model != nil && !valid {
				continue
			}
			result[id] = append(result[id], CompilerChoice{selected, pipeline, active.permission, strings.TrimSpace(name)})
		}
	}
	return result, nil
}

// WikiBinding retains only resolved settings. No user-provided chunk IDs,
// endpoint or index names cross the queue boundary.
type WikiBinding struct {
	DocID, TemplateID, LLMID, Mode string
	Config                         map[string]any
	language                       string
}

type selectedGroup struct {
	id   string
	rows []map[string]any
}

// Resolve only the requested tenant's groups and uniquely named children.
// Keep the selection order of each document independent from SQL ordering.
func selectedGroups(db *gorm.DB, tenant string, choices map[string][]CompilerChoice, lock bool) (map[kc.Selector]selectedGroup, error) {
	groups, children := map[string]bool{}, map[string]bool{}
	for _, options := range choices {
		for _, option := range options {
			if option.GroupID != "" {
				groups[option.GroupID] = true
			}
			if option.TemplateID != "" {
				children[option.TemplateID] = true
			}
		}
	}
	result := map[kc.Selector]selectedGroup{}
	if len(groups)+len(children) == 0 {
		return result, nil
	}
	query := sourceQuery(db, lock).Select("id", "templates").Where("tenant_id=?", tenant)
	if len(children) == 0 {
		query = query.Where("id IN ?", slices.Sorted(maps.Keys(groups)))
	} else if db.Dialector.Name() == "postgres" {
		query = query.Where("(id IN ? OR EXISTS (SELECT 1 FROM jsonb_array_elements(templates) AS t WHERE t->>'id' IN ?))", slices.Sorted(maps.Keys(groups)), slices.Sorted(maps.Keys(children)))
	}
	var rows []entity.CompilationTemplateGroup
	if err := query.Order("id").Find(&rows).Error; err != nil {
		return nil, err
	}
	for _, row := range rows {
		group := selectedGroup{id: row.ID}
		for _, raw := range row.Templates {
			item, _ := raw.(map[string]any)
			id := text(item, "id")
			if children[id] {
				selector := kc.Selector{TemplateID: id}
				if _, duplicate := result[selector]; duplicate {
					return nil, errors.New("ambiguous compiler template ID")
				}
				result[selector] = selectedGroup{row.ID, []map[string]any{item}}
			}
			group.rows = append(group.rows, item)
		}
		if groups[row.ID] {
			result[kc.Selector{GroupID: row.ID}] = group
		}
	}
	return result, nil
}

func wikiTemplate(ctx context.Context, db *gorm.DB, tenant string, option CompilerChoice, group selectedGroup) (*kc.Template, error) {
	var saved []kc.Template
	var err error
	if option.BuiltinCompilerID != "" {
		saved, err = kc.ResolveTemplates(ctx, db, tenant, option.Selector)
	} else if slices.ContainsFunc(group.rows, func(t map[string]any) bool { return text(t, "kind") == "wiki" }) {
		saved, err = kc.SavedTemplates(group.rows)
	}
	if err != nil {
		return nil, err
	}
	if len(saved) != 1 || saved[0].Variant != kc.VariantWiki {
		return nil, nil
	}
	return &saved[0], nil
}

// WikiBindings resolves a fresh, ordered source set. The returned digest is a
// publication fence, never a cache key: one new source must not invalidate MAP
// for every document. Callers verify current membership and write permission.
func WikiBindings(ctx context.Context, db *gorm.DB, kb *entity.Knowledgebase, user string, lock bool) ([]WikiBinding, string, error) {
	if db == nil || kb == nil || user == "" || kb.ID == "" || kb.TenantID == "" {
		return nil, "", errors.New("wiki: missing owner")
	}
	db = db.WithContext(ctx)
	current, tenant, err := authorize(db, scope{kb.TenantID, kb.ID}, lock)
	if err != nil {
		return nil, "", err
	}
	if err := sourceQuery(db, lock).Select("language", "pipeline_id").Where("id=? AND tenant_id=? AND status=?", kb.ID, kb.TenantID, "1").Take(current).Error; err != nil {
		return nil, "", err
	}
	var docs []entity.Document
	query := sourceQuery(db, lock).Select("id", "kb_id", "pipeline_id", "parser_config", "run", "update_time", "content_hash").Where("kb_id=? AND status=? AND run=?", kb.ID, "1", entity.TaskStatusDone)
	if err := query.Order("id").Find(&docs).Error; err != nil {
		return nil, "", err
	}
	byID := map[string]entity.Document{}
	for _, doc := range docs {
		byID[doc.ID] = doc
	}
	options, err := CompilerChoices(db, *current, user, byID, lock)
	if err != nil {
		return nil, "", err
	}
	selected, err := selectedGroups(db, kb.TenantID, options, lock)
	if err != nil {
		return nil, "", err
	}
	model := ModelScope(current, tenant)
	language := ""
	if current.Language != nil {
		language = *current.Language
	}
	fingerprint := []any{user, kb.TenantID, kb.ID, language, model.EmbeddingModel}
	var result []WikiBinding
	for _, doc := range docs {
		for _, option := range options[doc.ID] {
			group := selected[option.Selector]
			tpl, err := wikiTemplate(ctx, db, kb.TenantID, option, group)
			if err != nil {
				return nil, "", err
			}
			if tpl == nil {
				continue
			}
			mode, err := kc.TemplateMode(tpl.ParserConfig)
			if err != nil {
				return nil, "", err
			}
			if len(result) > 0 && result[0].Mode != mode {
				return nil, "", errors.New("all documents in a Wiki must use the same mode")
			}
			for _, raw := range []any{tpl.ParserConfig["llm_id"], doc.ParserConfig["llm_id"]} {
				if v, ok := raw.(string); raw != nil && (!ok || (v != "" && strings.TrimSpace(v) == "")) {
					return nil, "", errors.New("wiki: invalid model reference")
				}
			}
			llm := kc.FirstNonEmpty(text(tpl.ParserConfig, "llm_id"), option.Model, text(doc.ParserConfig, "llm_id"), model.LLMID)
			binding := WikiBinding{doc.ID, tpl.ID, llm, mode, tpl.ParserConfig, language}
			result = append(result, binding)
			fingerprint = append(fingerprint, []any{binding, doc.UpdateTime, doc.ContentHash, group.id, option})
			break
		}
	}
	payload, err := json.Marshal(fingerprint)
	if err != nil {
		return nil, "", err
	}
	return result, kc.StableRowID(string(payload)), ctx.Err()
}

func wikiOriginal(row map[string]any) bool {
	switch row["available_int"] {
	case nil, true, 1, int64(1), float64(1), "1":
	default:
		return false
	}
	for _, key := range []string{"compile_kwd", "knowledge_graph_kwd", "raptor_kwd", "toc_kwd", "is_parent", "parent_int"} {
		switch row[key] {
		case false, 0, int64(0), float64(0):
			continue
		}
		if !utility.IsEmpty(row[key]) {
			return false
		}
	}
	return true
}

func (w consumer) wikiChunks(ctx context.Context, kb *entity.Knowledgebase, doc string) ([]kc.Chunk, error) {
	const limit = 256
	order := (&types.OrderByExpr{}).Asc("chunk_order_int").Asc("page_num_int").Asc("top_int").Desc("create_timestamp_flt")
	if w.engineType == engine.EngineInfinity {
		order.Asc("id")
	}
	seen := map[string]bool{}
	var chunks []kc.Chunk
	total := int64(-1)
	for offset := 0; ; {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		response, err := w.store.Search(ctx, &types.SearchRequest{
			IndexNames: []string{w.base(kb)}, KbIDs: []string{kb.ID},
			Offset: offset, Limit: limit, OrderBy: order,
			Filter: map[string]any{"doc_id": doc, "available_int": 1, "must_not": map[string]any{"exists": "compile_kwd"}},
		})
		if err != nil {
			return nil, err
		}
		if response == nil || response.Total < 0 || len(response.Chunks) > limit || int64(offset+len(response.Chunks)) > response.Total ||
			(total >= 0 && total != response.Total) || (len(response.Chunks) == 0 && int64(offset) < response.Total) {
			return nil, errors.New("wiki: inconsistent source window")
		}
		total = response.Total
		for _, row := range response.Chunks {
			scopes, _, err := types.ConditionValues(row["kb_id"])
			id := text(row, "id")
			if err != nil || len(scopes) != 1 || scopes[0] != kb.ID || row["doc_id"] != doc || id == "" || seen[id] ||
				(row["tenant_id"] != nil && row["tenant_id"] != kb.TenantID) {
				return nil, errInvalidProduct
			}
			seen[id] = true
			value := text(row, "content_with_weight")
			if !wikiOriginal(row) || strings.TrimSpace(value) == "" {
				continue
			}
			chunks = append(chunks, kc.Chunk{ID: id, Content: value, Ordinal: len(chunks)})
		}
		offset += len(response.Chunks)
		if int64(offset) == total {
			break
		}
	}
	if len(chunks) == 0 {
		return nil, errors.New("wiki: no available source chunks")
	}
	return chunks, nil
}

func (w consumer) wikiSources(ctx context.Context, kb *entity.Knowledgebase, t *entity.Tenant, bindings []WikiBinding) ([]wiki.Source, error) {
	if len(bindings) == 0 {
		return nil, ctx.Err()
	}
	if w.resolve == nil || w.store == nil || kb == nil || t == nil || kb.TenantID != t.ID {
		return nil, errors.New("wiki: missing scoped dependencies")
	}
	sources := make([]wiki.Source, 0, len(bindings))
	for _, item := range bindings {
		chunks, err := w.wikiChunks(ctx, kb, item.DocID)
		if err != nil {
			return nil, err
		}
		scope := ModelScope(kb, t)
		scope.DocID = item.DocID
		scope.Variant = kc.VariantWiki
		scope.TemplateIDs = []string{item.TemplateID}
		scope.LLMID = item.LLMID
		deps, err := w.resolve(kc.WithScope(ctx, scope), w.db, t.ID, scope.LLMID, scope.EmbeddingModel)
		if err != nil {
			return nil, err
		}
		if deps.TenantID != t.ID || deps.DatasetID != kb.ID || deps.Chat == nil || deps.Embed == nil || scope.LLMID == "" || scope.EmbeddingModel == "" {
			return nil, errors.New("wiki: invalid dataset compiler dependencies")
		}
		param := kc.Param{}.Defaults()
		param.Variant = kc.VariantWiki
		param.LLMID = item.LLMID
		param.EmbeddingModel = scope.EmbeddingModel
		param.Language = item.language
		in := kc.Inputs{DocID: item.DocID, Chunks: chunks, VariantSpecific: map[string]any{"parser_config": item.Config}}
		sources = append(sources, wiki.Source{TemplateID: item.TemplateID, Deps: deps, Param: param, Inputs: in})
	}
	return sources, nil
}
