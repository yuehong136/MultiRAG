package service

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"strings"
	"unicode/utf8"

	"github.com/google/uuid"
	"gorm.io/gorm"

	catalog "multirag/api/db/init_data/compilation_templates"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

type CompilationTemplateInput struct {
	ID          string         `json:"id"`
	Name        string         `json:"name"`
	Description string         `json:"description"`
	Kind        string         `json:"kind"`
	Config      map[string]any `json:"config"`
}

type CompilationGroupInput struct {
	Name        *string                     `json:"name"`
	Description *string                     `json:"description"`
	Templates   *[]CompilationTemplateInput `json:"templates"`
}

func templateInteger(value any, minVal, maxVal int) bool {
	n, ok := value.(float64)
	return ok && math.Trunc(n) == n && n >= float64(minVal) && n <= float64(maxVal)
}

func templateText(value any, limit int, required bool) bool {
	if value == nil && !required {
		return true
	}
	text, ok := value.(string)
	return ok && (!required || strings.TrimSpace(text) != "") && utf8.RuneCountInString(text) <= limit
}

func validateCompilationTemplate(t CompilationTemplateInput) error {
	cfg := t.Config
	if t.Kind == "wiki" && cfg != nil {
		mode, err := kc.TemplateMode(cfg)
		if err != nil {
			return invalidCompilation(err.Error())
		}
		cfg["mode"] = mode
	}
	raw, err := json.Marshal(cfg)
	if err != nil || cfg == nil || len(raw) > 65535 || len(t.Name) > 128 || t.Name == "" || utf8.RuneCountInString(t.Description) > 1024 {
		return invalidCompilation("Invalid template name or configuration")
	}
	kind := t.Kind
	switch kind {
	case "session_graph", "session_essence":
		kind = "knowledge_graph"
	case "wiki", "tree", "mind_map", "page_index", "timeline", "knowledge_graph", "empty", "hypergraph", "list", "set":
	default:
		return invalidCompilation("Invalid template kind")
	}
	if actual, ok := cfg["kind"]; ok && actual != kind {
		return invalidCompilation("Invalid template kind")
	}
	cfg["kind"] = kind
	if !templateText(cfg["global_rules"], 4096, false) || !templateText(cfg["rechunk_rules"], 65535, false) {
		return invalidCompilation("Invalid template rules")
	}
	if value, set := cfg["rechunk"]; set {
		if enabled, ok := value.(bool); !ok || enabled && (kind == "tree" || kind == "wiki" || kind == "empty" || kind != t.Kind) {
			return invalidCompilation("Invalid semantic rechunking")
		}
	}
	if kind == "wiki" {
		if _, old := cfg["page_example"]; old || !templateText(cfg["instruction"], 65535, false) || !templateText(cfg["example"], 65535, false) {
			return invalidCompilation("Expected Wiki instruction and example")
		}
	}
	if value, set := cfg["llm_id"]; set {
		id, ok := value.(string)
		if !ok || id != "" && !models.IsRegisteredModelID(id) {
			return invalidCompilation("Expected a registered chat model ID")
		}
	}
	if raw, set := cfg["synthesis"]; set {
		opts, ok := raw.(map[string]any)
		if !ok {
			return invalidCompilation("Invalid synthesis settings")
		}
		if value, exists := opts["enabled"]; exists {
			enabled, ok := value.(bool)
			if !ok || enabled && (kind != "knowledge_graph" || !templateText(opts["example"], 4096, true) || opts["compile_kwd"] != nil && opts["compile_kwd"] != "essence" && opts["compile_kwd"] != "artifact_page") {
				return invalidCompilation("Invalid synthesis settings")
			}
		}
	}
	opts, ok := cfg["raptor"].(map[string]any)
	if _, set := cfg["raptor"]; set && !ok {
		return invalidCompilation("Invalid RAPTOR settings")
	}
	if kind == "tree" {
		if opts == nil {
			opts = map[string]any{}
			cfg["raptor"] = opts
		}
		if _, ok := opts["tree_order"]; !ok {
			opts["tree_order"] = float64(4)
		}
		if !templateInteger(opts["tree_order"], 2, 16) {
			return invalidCompilation("Tree order must be between 2 and 16")
		}
		if value, ok := opts["max_token"]; ok && !templateInteger(value, 1, math.MaxInt) {
			return invalidCompilation("Invalid tree summary length")
		}
		if value, ok := opts["rechunk"]; ok {
			if _, ok := value.(bool); !ok {
				return invalidCompilation("Invalid tree rechunking")
			}
		}
		delete(opts, "threshold")
	}
	for section, keys := range map[string][2]string{"entity": {"type", "description"}, "relation": {"type", "description"}, "claim": {"statement", "subject"}, "concept": {"term", "definition_excerpt"}} {
		raw, set := cfg[section]
		if !set {
			continue
		}
		block, ok := raw.(map[string]any)
		if !ok {
			return invalidCompilation("Invalid template fields")
		}
		if _, set = block["fields"]; !set {
			continue
		}
		fields, ok := block["fields"].([]any)
		if !ok {
			return invalidCompilation("Invalid template fields")
		}
		seen := map[string]bool{}
		for _, raw := range fields {
			field, ok := raw.(map[string]any)
			empty := ok && kind == "tree"
			for _, v := range field {
				if v != "" && v != nil {
					empty = false
				}
			}
			if empty {
				continue
			}
			if !ok || !templateText(field[keys[0]], 1024, true) || !templateText(field[keys[1]], 1024, true) || !templateText(field["rule"], 1024, false) {
				return invalidCompilation("Invalid " + section + " field")
			}
			if keys[0] == "type" {
				name := strings.TrimSpace(field["type"].(string))
				if seen[name] {
					return invalidCompilation("Duplicate template field type")
				}
				seen[name] = true
			}
		}
	}
	return nil
}

func groupTemplates(db *gorm.DB, group *entity.CompilationTemplateGroup, templates []CompilationTemplateInput, create bool) error {
	if len(templates) == 0 || len(templates) > 64 {
		return invalidCompilation("Expected 1 to 64 templates")
	}
	prior := map[string]string{}
	var order []string
	for _, raw := range group.Templates {
		item, ok := raw.(map[string]any)
		id, _ := item["id"].(string)
		kind, _ := item["kind"].(string)
		if !ok || id == "" || kind == "" || prior[id] != "" {
			return errors.New("invalid stored template identity")
		}
		prior[id] = kind
		order = append(order, id)
	}
	positional := true
	for _, t := range templates {
		if t.ID != "" {
			positional = false
		}
	}
	seen, names, models := map[string]bool{}, map[string]bool{}, map[string]bool{}
	children := make(entity.JSONSlice, 0, len(templates))
	group.Scope = "file"
	rechunk := false
	for i, t := range templates {
		t.Name = strings.TrimSpace(t.Name)
		if err := validateCompilationTemplate(t); err != nil {
			return err
		}
		if names[t.Name] {
			return invalidCompilation("Duplicate template name")
		}
		names[t.Name] = true
		if t.Kind == "wiki" {
			if len(templates) != 1 {
				return invalidCompilation("A Wiki template requires its own group")
			}
			group.Scope = "dataset"
		}
		if t.Kind == "tree" && t.Config["raptor"].(map[string]any)["rechunk"] == true {
			if rechunk {
				return invalidCompilation("Only one tree may rechunk")
			}
			rechunk = true
		}
		id := t.ID
		if id != "" && prior[id] == "" {
			if !create {
				return invalidCompilation("Template does not belong to this group")
			}
			if _, err := catalog.Lookup(id); err != nil {
				return invalidCompilation("Unknown built-in compiler")
			}
			id = ""
		}
		if id == "" {
			if positional && i < len(order) {
				id = order[i]
			} else {
				id = strings.ReplaceAll(uuid.NewString(), "-", "")
			}
		}
		if seen[id] || t.Kind == "empty" && prior[id] != "empty" {
			return invalidCompilation("Invalid template identity")
		}
		seen[id] = true
		if model, _ := t.Config["llm_id"].(string); model != "" {
			models[model] = true
		}
		children = append(children, map[string]any{"id": id, "name": t.Name, "kind": t.Kind, "description": t.Description, "config": t.Config})
	}
	ids := make([]string, 0, len(models))
	for id := range models {
		ids = append(ids, id)
	}
	count, err := dao.CompilationChatIDs(db, group.TenantID, ids)
	if err != nil {
		return err
	}
	if count != int64(len(ids)) {
		return invalidCompilation("Unknown or unavailable chat model")
	}
	group.Templates = children
	return nil
}

func renderCompilationGroup(group entity.CompilationTemplateGroup, model string) (map[string]any, error) {
	for _, raw := range group.Templates {
		item, ok := raw.(map[string]any)
		if !ok {
			return nil, errors.New("invalid stored template")
		}
		if err := fillCompilationModel(item, model); err != nil {
			return nil, err
		}
		if item["kind"] == "wiki" {
			cfg := item["config"].(map[string]any)
			mode, err := kc.TemplateMode(cfg)
			if err != nil {
				return nil, invalidCompilation(err.Error())
			}
			cfg["mode"] = mode
		}
	}
	return map[string]any{"id": group.ID, "name": group.Name, "description": group.Description, "scope": group.Scope, "create_time": group.CreateTime, "update_time": group.UpdateTime, "templates": group.Templates}, nil
}

func ListCompilationGroups(ctx context.Context, db *gorm.DB, tenant string, params dao.CompilationGroupQuery) (any, error) {
	if params.Scope != "" && params.Scope != "dataset" && params.Scope != "file" {
		return nil, invalidCompilation("Unknown compilation scope")
	}
	db = db.WithContext(ctx)
	model, err := compilationDefault(db, tenant)
	if err != nil {
		return nil, err
	}
	groups, total, err := dao.ListCompilationGroups(db, tenant, params)
	if err != nil {
		return nil, err
	}
	result := make([]map[string]any, 0, len(groups))
	for _, group := range groups {
		item, err := renderCompilationGroup(group, model)
		if err != nil {
			return nil, err
		}
		result = append(result, item)
	}
	return map[string]any{"groups": result, "total": total}, nil
}

func findCompilationGroup(db *gorm.DB, tenant, id string, lock bool) (entity.CompilationTemplateGroup, error) {
	group, err := dao.CompilationGroup(db, tenant, id, lock)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return group, missingCompilation("Unknown compilation group")
	}
	return group, err
}

func CompilationGroup(ctx context.Context, db *gorm.DB, tenant, id string) (any, error) {
	db = db.WithContext(ctx)
	model, err := compilationDefault(db, tenant)
	if err != nil {
		return nil, err
	}
	group, err := findCompilationGroup(db, tenant, id, false)
	if err != nil {
		return nil, err
	}
	return renderCompilationGroup(group, model)
}

func SaveCompilationGroup(ctx context.Context, db *gorm.DB, tenant, id string, body CompilationGroupInput) (any, error) {
	create := id == ""
	var result map[string]any
	err := db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		model, err := compilationDefault(tx, tenant)
		if err != nil {
			return err
		}
		group := entity.CompilationTemplateGroup{TenantID: tenant}
		if create {
			if body.Name == nil || body.Templates == nil {
				return invalidCompilation("Name and templates are required")
			}
			group.ID = strings.ReplaceAll(uuid.NewString(), "-", "")
		} else {
			group, err = findCompilationGroup(tx, tenant, id, true)
			if err != nil {
				return err
			}
		}
		if body.Name != nil {
			group.Name = strings.TrimSpace(*body.Name)
			if group.Name == "" || len(group.Name) > 128 {
				return invalidCompilation("Invalid group name")
			}
		}
		if body.Description != nil {
			group.Description = *body.Description
			if utf8.RuneCountInString(group.Description) > 1024 {
				return invalidCompilation("Description too long")
			}
		}
		if body.Templates != nil {
			if err := groupTemplates(tx, &group, *body.Templates, create); err != nil {
				return err
			}
		}
		if create {
			err = tx.Create(&group).Error
		} else {
			err = tx.Model(&group).Where("tenant_id=?", tenant).Select("name", "scope", "description", "templates", "update_time", "update_date").Updates(&group).Error
		}
		if err != nil {
			var code interface{ SQLState() string }
			if errors.Is(err, gorm.ErrDuplicatedKey) || errors.As(err, &code) && code.SQLState() == "23505" {
				return &CompilationError{http.StatusConflict, "Duplicated compilation template group name"}
			}
			return err
		}
		result, err = renderCompilationGroup(group, model)
		return err
	})
	return result, err
}

func DeleteCompilationGroup(ctx context.Context, db *gorm.DB, tenant, id string) (any, error) {
	err := db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if _, err := compilationDefault(tx, tenant); err != nil {
			return err
		}
		group, err := findCompilationGroup(tx, tenant, id, true)
		if err != nil {
			return err
		}
		used, err := dao.CompilationGroupInUse(tx, tenant, id)
		if err != nil {
			return err
		}
		if used {
			return &CompilationError{http.StatusConflict, "Remove this template group from its datasets and documents before deleting it"}
		}
		return tx.Where("tenant_id=?", tenant).Delete(&group).Error
	})
	return err == nil, err
}
