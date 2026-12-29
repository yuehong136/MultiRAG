package service

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"maps"
	"reflect"
	"slices"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	catalog "multirag/api/db/init_data/compilation_templates"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/ingestion/component/knowledge_compiler/structure"
	knowledgecompile "multirag/internal/ingestion/knowledge_compile"
)

type artifactBinding struct{ name, kind string }
type artifactBindings struct {
	templates map[string]artifactBinding
	selected  map[string]map[string]bool
}

func structureKind(kind string) string {
	switch strings.ToLower(strings.ReplaceAll(strings.TrimSpace(kind), "-", "_")) {
	case "graph", "knowledge_graph":
		return "knowledge_graph"
	case "mindmap", "mind_map":
		return "mind_map"
	case "timeline", "session_graph", "session_essence", "tree", "page_index", "wiki":
		return strings.ToLower(strings.ReplaceAll(strings.TrimSpace(kind), "-", "_"))
	default:
		return ""
	}
}

func pipelineID(doc entity.Document, kb entity.Knowledgebase) string {
	for _, id := range []*string{doc.PipelineID, kb.PipelineID} {
		if id != nil && *id != "" {
			return *id
		}
	}
	return ""
}

// Resolve saved choices and visible Compiler nodes once for the whole
// dataset. An incomplete selector or a private canvas cannot grant access.
func (a *DatasetArtifacts) bindings() (artifactBindings, error) {
	result := artifactBindings{templates: map[string]artifactBinding{}, selected: map[string]map[string]bool{}}
	var groups []entity.CompilationTemplateGroup
	if err := a.db.Select("id", "templates").Where("tenant_id=?", a.kb.TenantID).Find(&groups).Error; err != nil {
		return result, err
	}
	byGroup := map[string][]string{}
	for _, group := range groups {
		for _, raw := range group.Templates {
			t, _ := raw.(map[string]any)
			id := artifactText(t, "id")
			if _, found := result.templates[id]; found || id == "" {
				return result, artifactConflict()
			}
			result.templates[id] = artifactBinding{artifactText(t, "name"), artifactText(t, "kind")}
			byGroup[group.ID] = append(byGroup[group.ID], id)
		}
	}
	ids := map[string]bool{}
	for _, doc := range a.docs {
		if id := pipelineID(doc, a.kb); id != "" {
			ids[id] = true
		}
	}
	pipelines := map[string]map[string]any{}
	if len(ids) != 0 {
		var canvases []entity.UserCanvas
		q := a.db.Select("id", "dsl").Where("user_id=? AND canvas_category=? AND id IN ?", a.kb.TenantID, "dataflow_canvas", slices.Collect(maps.Keys(ids)))
		if a.user != a.kb.TenantID {
			q = q.Where("permission=?", "team")
		}
		if err := q.Find(&canvases).Error; err != nil {
			return result, err
		}
		for _, canvas := range canvases {
			dsl := map[string]any(canvas.DSL)
			if wrapped, ok := dsl["dsl"].(map[string]any); ok {
				dsl = wrapped
			}
			if kc.ValidateCanvasSelectors(dsl, false) != nil {
				continue
			}
			pipelines[canvas.ID], _ = dsl["components"].(map[string]any)
		}
	}
	for id, doc := range a.docs {
		if doc.Run == nil || *doc.Run != string(entity.TaskStatusDone) {
			continue
		}
		result.selected[id] = map[string]bool{}
		add := func(selector kc.Selector) {
			for _, item := range byGroup[selector.GroupID] {
				result.selected[id][item] = true
			}
			if selector.TemplateID != "" && result.templates[selector.TemplateID].kind != "" {
				result.selected[id][selector.TemplateID] = true
			}
			if builtin := selector.BuiltinCompilerID; builtin != "" {
				if spec, err := catalog.Lookup(builtin); err == nil {
					result.templates[builtin] = artifactBinding{artifactText(spec, "display_name"), artifactText(spec, "kind")}
					result.selected[id][builtin] = true
				}
			}
		}
		if group := artifactText(doc.ParserConfig, "compilation_template_group_id"); group != "" {
			add(kc.Selector{GroupID: group})
		}
		for key, raw := range pipelines[pipelineID(doc, a.kb)] {
			node, _ := raw.(map[string]any)
			obj, _ := node["obj"].(map[string]any)
			if !strings.EqualFold(strings.TrimSpace(artifactText(obj, "component_name")), "Compiler") {
				continue
			}
			params, _ := obj["params"].(map[string]any)
			selected, err := kc.ParseSelector(params, true)
			if err != nil {
				continue
			}
			if value, exists := doc.ParserConfig[key]; exists {
				override, ok := value.(map[string]any)
				if !ok {
					continue
				}
				next, err := kc.ParseSelector(override, false)
				if err != nil {
					continue
				}
				if next != (kc.Selector{}) {
					selected = next
				}
			}
			add(selected)
		}
	}
	return result, nil
}

func (a *DatasetArtifacts) checkedStructure(data any, prior artifactBindings) (any, error) {
	latest, err := a.bindings()
	if err != nil {
		return nil, err
	}
	if !reflect.DeepEqual(prior, latest) {
		return nil, artifactConflict()
	}
	return a.checked(data)
}

func (a *DatasetArtifacts) Alteration(ctx context.Context, raw string) (any, error) {
	kind := structureKind(cmp.Or(raw, "wiki"))
	if !slices.Contains([]string{"wiki", "knowledge_graph", "mind_map", "timeline", "tree"}, kind) {
		return nil, artifactInvalid("Expected wiki, graph, mindmap, timeline or tree")
	}
	if err := a.publication(ctx); err != nil {
		return nil, err
	}
	bindings, err := a.bindings()
	if err != nil {
		return nil, err
	}
	accepts := func(k string) bool { return structureKind(k) == kind || kind == "tree" && k == "page_index" }
	involved, eligible := map[string]bool{}, map[string]bool{}
	for doc, templates := range bindings.selected {
		for id := range templates {
			if accepts(bindings.templates[id].kind) {
				eligible[doc] = true
			}
		}
	}
	for _, row := range a.pub.Rows {
		if !accepts(artifactText(row, "compilation_template_kind_kwd")) {
			continue
		}
		for _, doc := range artifactStrings(row["source_doc_ids"]) {
			involved[doc] = true
		}
	}
	added, removed := []string{}, []string{}
	for id := range eligible {
		if !involved[id] {
			added = append(added, id)
		}
	}
	for id := range involved {
		if _, ok := a.docs[id]; !ok {
			removed = append(removed, id)
		}
	}
	slices.Sort(added)
	slices.Sort(removed)
	sorted := func(set map[string]bool) []string {
		out := slices.Sorted(maps.Keys(set))
		if out == nil {
			return []string{}
		}
		return out
	}
	return a.checkedStructure(map[string]any{
		"involved_doc_ids": sorted(involved), "eligible_doc_ids": sorted(eligible), "newly_uploaded_doc_ids": added,
		"removed_doc_ids": removed, "newly_uploaded": len(added), "removed": len(removed),
	}, bindings)
}

func (a *DatasetArtifacts) docProducts(snapshot entity.KnowledgeCompileDoc) ([]map[string]any, error) {
	var rows []map[string]any
	if json.Unmarshal([]byte(snapshot.Products), &rows) != nil || len(rows) == 0 {
		return nil, artifactConflict()
	}
	seen := map[string]bool{}
	for _, row := range rows {
		id := artifactText(row, "id")
		if id == "" || seen[id] || row["scope_kwd"] != "doc" || row["doc_id"] != snapshot.DocID || row["tenant_id"] != a.kb.TenantID ||
			row["kb_id"] != a.kb.ID || !slices.Equal(artifactStrings(row["source_doc_ids"]), []string{snapshot.DocID}) {
			return nil, artifactConflict()
		}
		seen[id] = true
	}
	return rows, nil
}

func graphTemplate(row map[string]any) string {
	if row["compile_kwd"] == "raptor_graph" {
		return "raptor"
	}
	if row["compile_kwd"] == "wiki_page" || row["compile_kwd"] == "dataset_nav" {
		return ""
	}
	switch row["kc_kind"] {
	case "root", "summary", "node", "relation", "entity", "graph":
		if ids := artifactStrings(row["compilation_template_ids"]); len(ids) == 1 {
			return ids[0]
		}
	}
	return ""
}

type artifactGraph struct {
	kind    string
	rows    []map[string]any
	preview bool
}

// Project only the current per-document snapshots. Reuse the compiler's own
// entity and relation parsing so retrieval and display agree on aliases.
func (a *DatasetArtifacts) project(g artifactGraph, keywords string) ([]map[string]any, []map[string]any, error) {
	var products []kc.Product
	entities, edges := []map[string]any{}, []map[string]any{}
	parents := map[string]string{}
	byName := map[string][]map[string]any{}
	for _, row := range g.rows {
		kind := artifactText(row, "kc_kind")
		switch kind {
		case "root", "summary", "node":
			name := cmp.Or(artifactText(row, "kc_name"), artifactText(row, "kc_title"))
			if name == "" {
				continue
			}
			parents[artifactText(row, "id")] = name
			entities = append(entities, map[string]any{"name": name, "type": kind, "description": row["content_with_weight"], "source_chunk_ids": artifactStrings(row["source_chunk_ids"])})
			byName[name] = append(byName[name], row)
		case "entity", "relation":
			raw := artifactText(row, "content_with_weight")
			var payload map[string]any
			if err := json.Unmarshal([]byte(raw), &payload); err != nil {
				return nil, nil, err
			}
			if kind == "entity" {
				name := cmp.Or(artifactText(payload, "name"), artifactText(row, "kc_name"))
				byName[name] = append(byName[name], row)
			}
			products = append(products, kc.Product{Content: raw, Meta: map[string]any{"kind": kind, "source_chunk_ids": artifactStrings(row["source_chunk_ids"])}})
		}
	}
	for _, row := range g.rows {
		from, to := parents[artifactText(row, "parent_kwd")], parents[artifactText(row, "id")]
		if from != "" && to != "" {
			edges = append(edges, map[string]any{"from": from, "to": to, "type": "contains"})
		}
	}
	if len(products) > 0 {
		graph := structure.RebuildStructureGraph(products)
		nodes, _ := graph["entities"].([]map[string]any)
		links, _ := graph["relations"].([]map[string]any)
		entities = append(entities, nodes...)
		edges = append(edges, links...)
	} else if len(entities) == 0 {
		for _, row := range g.rows {
			if row["kc_kind"] != "graph" && row["compile_kwd"] != "raptor_graph" {
				continue
			}
			var graph struct{ Entities, Relations []map[string]any }
			if err := json.Unmarshal([]byte(artifactText(row, "content_with_weight")), &graph); err != nil {
				return nil, nil, err
			}
			entities = append(entities, graph.Entities...)
			edges = append(edges, graph.Relations...)
		}
	}
	hits := map[string]bool{}
	names := map[string]bool{}
	keywords = strings.ToLower(strings.TrimSpace(keywords))
	for _, node := range entities {
		name := artifactText(node, "name")
		names[name] = true
		aliases := artifactStrings(node["aliases"])
		node["aliases"] = aliases
		if keywords == "" || strings.Contains(strings.ToLower(name+" "+strings.Join(aliases, " ")), keywords) {
			hits[name] = true
		}
		byDoc := map[string]map[string]bool{}
		for _, row := range byName[name] {
			ids := artifactStrings(row["source_doc_ids"])
			for _, id := range ids {
				if byDoc[id] == nil {
					byDoc[id] = map[string]bool{}
				}
				// Merged rows carry a union, not a per-document chunk map.
				if len(ids) == 1 {
					for _, chunk := range artifactStrings(row["source_chunk_ids"]) {
						byDoc[id][chunk] = true
					}
				}
			}
		}
		sources := []map[string]any{}
		for _, id := range slices.Sorted(maps.Keys(byDoc)) {
			source := map[string]any{"document_id": id, "chunk_ids": append([]string{}, slices.Sorted(maps.Keys(byDoc[id]))...)}
			if name := a.docs[id].Name; name != nil {
				source["document_name"] = *name
			}
			sources = append(sources, source)
		}
		node["sources"] = sources
	}
	keep := maps.Clone(hits)
	edges = slices.DeleteFunc(edges, func(edge map[string]any) bool {
		from, to := artifactText(edge, "from"), artifactText(edge, "to")
		if !names[from] || !names[to] || !hits[from] && !hits[to] {
			return true
		}
		keep[from], keep[to] = true, true
		return false
	})
	entities = slices.DeleteFunc(entities, func(item map[string]any) bool { return !keep[artifactText(item, "name")] })
	return entities, edges, nil
}

func (a *DatasetArtifacts) Structure(ctx context.Context, doc, kind, keywords string) (any, error) {
	aggregate := doc == ""
	if aggregate {
		kind = structureKind(kind)
		if !slices.Contains([]string{"knowledge_graph", "mind_map", "timeline", "session_graph", "session_essence"}, kind) {
			return nil, artifactInvalid("Expected graph, mindmap, timeline, session_graph or session_essence")
		}
	}
	if err := a.publication(ctx); err != nil {
		return nil, err
	}
	if _, ok := a.docs[doc]; !aggregate && !ok {
		return nil, missingCompilation("Document not found")
	}
	bindings, err := a.bindings()
	if err != nil {
		return nil, err
	}
	groups := map[string]*artifactGraph{}
	add := func(key string, row map[string]any, preview bool) {
		if groups[key] == nil {
			groups[key] = &artifactGraph{kind: artifactText(row, "compilation_template_kind_kwd"), preview: preview}
		}
		g := groups[key]
		g.rows = append(g.rows, row)
	}
	published, stale := map[string]bool{}, false
	invalid := map[string]bool{}
	required := map[[2]string]bool{}
	if aggregate {
		for _, row := range a.pub.Rows {
			key := graphTemplate(row)
			if key == "" || structureKind(artifactText(row, "compilation_template_kind_kwd")) != kind {
				continue
			}
			published[key] = true
			for _, id := range artifactStrings(row["source_doc_ids"]) {
				required[[2]string{id, key}] = true
				if !bindings.selected[id][key] || structureKind(bindings.templates[key].kind) != kind {
					invalid[key] = true
				}
			}
			add(key, row, false)
		}
	}
	q := a.db.Where("tenant_id=? AND dataset_id=?", a.kb.TenantID, a.kb.ID)
	if !aggregate {
		q = q.Where("doc_id=?", doc)
	}
	var snapshots []entity.KnowledgeCompileDoc
	if err := q.Order("doc_id").Find(&snapshots).Error; err != nil {
		return nil, err
	}
	for _, snapshot := range snapshots {
		if _, exists := a.docs[snapshot.DocID]; !exists {
			continue
		}
		rows, err := a.docProducts(snapshot)
		if err != nil {
			return nil, err
		}
		for _, row := range rows {
			key := graphTemplate(row)
			if key == "" {
				continue
			}
			if aggregate {
				if !bindings.selected[snapshot.DocID][key] || structureKind(artifactText(row, "compilation_template_kind_kwd")) != kind {
					continue
				}
				if published[key] {
					delete(required, [2]string{snapshot.DocID, key})
					if snapshot.Revision > a.pub.Applied {
						invalid[key] = true
					}
					continue
				}
			}
			add(key, row, aggregate)
		}
	}
	for pair := range required {
		invalid[pair[1]] = true
	}
	out := []map[string]any{}
	for _, key := range slices.Sorted(maps.Keys(groups)) {
		g := groups[key]
		if invalid[key] {
			stale = true
			continue
		}
		nodes, edges, err := a.project(*g, keywords)
		if err != nil {
			return nil, err
		}
		if strings.TrimSpace(keywords) != "" && len(nodes) == 0 {
			continue
		}
		name := cmp.Or(bindings.templates[key].name, key)
		item := map[string]any{"template_id": key, "template_name": name, "kind": g.kind, "entities": nodes, "relations": edges}
		if g.preview {
			item["document_preview"] = true
		}
		out = append(out, item)
	}
	result := map[string]any{"templates": out}
	if aggregate {
		result["kind"] = kind
		result["stale"] = stale
		result["can_write"] = a.writable
	}
	return a.checkedStructure(result, bindings)
}

func (a *DatasetArtifacts) DeleteStructure(ctx context.Context, doc, id string) (any, error) {
	if err := a.requireWrite(); err != nil {
		return nil, err
	}
	if strings.TrimSpace(id) == "" || len(id) > 128 {
		return nil, artifactInvalid("Expected one template ID")
	}
	if err := a.loadDocuments(); err != nil {
		return nil, err
	}
	if _, ok := a.docs[doc]; !ok {
		return nil, missingCompilation("Document not found")
	}
	var count int
	var event *knowledgecompile.Event
	err := a.mutateIndex(ctx, func(tx *gorm.DB, restore *[]map[string]any) error {
		var snapshot entity.KnowledgeCompileDoc
		scope := func(db *gorm.DB) *gorm.DB {
			return db.Where("tenant_id=? AND dataset_id=? AND doc_id=?", a.kb.TenantID, a.kb.ID, doc)
		}
		err := scope(tx).Clauses(clause.Locking{Strength: "UPDATE"}).Take(&snapshot).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil
		}
		if err != nil {
			return err
		}
		rows, err := a.docProducts(snapshot)
		if err != nil {
			return err
		}
		removed := map[string]bool{}
		var keep []map[string]any
		for _, row := range rows {
			if graphTemplate(row) == id {
				removed[artifactText(row, "id")] = true
			} else {
				keep = append(keep, row)
			}
		}
		if len(removed) == 0 {
			return nil
		}
		// Validate every physical row before deleting any. Never use a
		// broad doc_id, template or provenance filter on its own.
		filter := map[string]any{"id": slices.Sorted(maps.Keys(removed)), "doc_id": doc}
		physical, err := a.managementRows(ctx, filter)
		if err != nil {
			return err
		}
		for _, row := range physical {
			if !removed[artifactText(row, "id")] || row["doc_id"] != doc || !slices.Equal(artifactStrings(row["compilation_template_ids"]), []string{id}) {
				return artifactConflict()
			}
		}
		if len(keep) == 0 {
			event, err = knowledgecompile.Withdraw(tx, a.kb.TenantID, a.kb.ID, []string{doc})
		} else {
			payload, e := json.Marshal(keep)
			if e != nil {
				return e
			}
			if e = scope(tx.Model(&entity.KnowledgeCompileDoc{})).Update("products", string(payload)).Error; e != nil {
				return e
			}
			event, err = knowledgecompile.RefreshDocument(tx, a.kb.TenantID, a.kb.ID, doc)
		}
		if err != nil {
			return err
		}
		if len(physical) > 0 {
			*restore = physical
			n, e := a.store.DeleteChunks(ctx, filter, a.indexName(), a.kb.ID)
			if e != nil {
				return e
			}
			if n != int64(len(physical)) {
				return artifactConflict()
			}
		}
		count = len(removed)
		return nil
	})
	if err != nil {
		return nil, err
	}
	if event != nil {
		knowledgecompile.Notify(ctx, event)
	}
	return map[string]any{"deleted": count}, nil
}
