package service

import (
	"context"
	"errors"
	"maps"
	"reflect"
	"slices"
	"strings"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/engine/types"
	"multirag/internal/entity"
)

type compiledSkill struct {
	key, title, id, parent string
	links                  []string
	row                    map[string]any
}
type compiledSkills struct {
	nodes  map[string]compiledSkill
	roots  []string
	hidden bool
}

func engineValue(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	if ids := artifactStrings(v); len(ids) == 1 {
		return ids[0]
	}
	return ""
}

func (a *DatasetArtifacts) managementRows(ctx context.Context, filter map[string]any) ([]map[string]any, error) {
	if a.store == nil {
		return nil, errors.New("compilation index unavailable")
	}
	if exists, err := a.store.ChunkStoreExists(ctx, a.indexName(), a.kb.ID); err != nil || !exists {
		return nil, err
	}
	result, err := a.store.Search(ctx, &types.SearchRequest{
		IndexNames: []string{a.indexName()}, KbIDs: []string{a.kb.ID}, IncludeUnavailable: true, Filter: filter, Limit: 10000,
	})
	if err != nil {
		return nil, err
	}
	if result == nil || result.Total != int64(len(result.Chunks)) {
		return nil, errors.New("incomplete compiled artifact snapshot")
	}
	seen := map[string]bool{}
	for i, raw := range result.Chunks {
		id := artifactText(raw, "id")
		if id == "" || seen[id] || engineValue(raw["kb_id"]) != a.kb.ID || raw["tenant_id"] != nil && engineValue(raw["tenant_id"]) != a.kb.TenantID {
			return nil, artifactConflict()
		}
		row := maps.Clone(raw)
		delete(row, "_score")
		delete(row, "highlight")
		seen[id] = true
		result.Chunks[i] = row
	}
	return result.Chunks, nil
}

func (a *DatasetArtifacts) restoreRows(ctx context.Context, rows []map[string]any) error {
	if len(rows) == 0 {
		return nil
	}
	repair, cancel := context.WithTimeout(context.WithoutCancel(ctx), 20*time.Second)
	defer cancel()
	if r, ok := a.store.(interface {
		RestoreChunkHistory(context.Context, []map[string]any, string, string) error
	}); ok {
		return r.RestoreChunkHistory(repair, rows, a.indexName(), a.kb.ID)
	}
	docs := make([]map[string]any, 0, len(rows))
	for _, row := range rows {
		doc := maps.Clone(row)
		delete(doc, "_id")
		docs = append(docs, doc)
	}
	failed, err := a.store.InsertChunks(repair, docs, a.indexName(), a.kb.ID)
	if len(failed) != 0 {
		return errors.Join(err, errors.New("compiled artifact rollback incomplete"))
	}
	return err
}

// Management operations are serialized by the dataset row. Any external
// mutation is compensated with the captured physical rows on failure.
func (a *DatasetArtifacts) mutateIndex(ctx context.Context, mutate func(*gorm.DB, *[]map[string]any) error) error {
	if err := a.requireWrite(); err != nil {
		return err
	}
	var restore []map[string]any
	err := a.db.Transaction(func(tx *gorm.DB) error {
		var kb entity.Knowledgebase
		if err := tx.Select("id").Where("tenant_id=? AND id=?", a.kb.TenantID, a.kb.ID).
			Clauses(clause.Locking{Strength: "UPDATE"}).Take(&kb).Error; err != nil {
			return err
		}
		if err := a.recheck(tx, true); err != nil {
			return err
		}
		if err := mutate(tx, &restore); err != nil {
			repair := a.restoreRows(ctx, restore)
			restore = nil
			return errors.Join(err, repair)
		}
		return nil
	})
	if err != nil {
		return errors.Join(err, a.restoreRows(ctx, restore))
	}
	return nil
}

func (a *DatasetArtifacts) skillSnapshot(ctx context.Context) (compiledSkills, error) {
	if err := a.loadDocuments(); err != nil {
		return compiledSkills{}, err
	}
	rows, err := a.managementRows(ctx, map[string]any{"compile_kwd": "skill_all"})
	if err != nil {
		return compiledSkills{}, err
	}
	tree := compiledSkills{nodes: map[string]compiledSkill{}}
	for _, row := range rows {
		key := engineValue(row["kwd"])
		if _, exists := tree.nodes[key]; exists || strings.TrimSpace(key) == "" || engineValue(row["compile_kwd"]) != "skill_all" {
			return tree, artifactConflict()
		}
		if !a.visible(row) {
			tree.hidden = true
		}
		parents := artifactStrings(row["inlinks_kwd"])
		if len(parents) > 1 {
			return tree, artifactConflict()
		}
		item := compiledSkill{key: key, title: engineValue(row["title_kwd"]), id: artifactText(row, "id"), links: artifactStrings(row["outlinks_kwd"]), row: row}
		if len(parents) == 1 {
			item.parent = parents[0]
		} else {
			tree.roots = append(tree.roots, key)
		}
		tree.nodes[key] = item
	}
	// A branch name, edge count or parent link can disclose a revoked
	// document too, so a partially visible tree cannot be served or modified.
	if tree.hidden {
		return compiledSkills{hidden: true, nodes: map[string]compiledSkill{}}, nil
	}
	slices.Sort(tree.roots)
	seen := map[string]bool{}
	var visit func(string, string, int) error
	visit = func(key, parent string, depth int) error {
		node, ok := tree.nodes[key]
		if !ok || seen[key] || depth > 512 || node.parent != parent {
			return artifactConflict()
		}
		seen[key] = true
		for _, child := range node.links {
			if err := visit(child, key, depth+1); err != nil {
				return err
			}
		}
		return nil
	}
	for _, root := range tree.roots {
		if err := visit(root, "", 1); err != nil {
			return tree, err
		}
	}
	if len(seen) != len(tree.nodes) {
		return tree, artifactConflict()
	}
	return tree, nil
}

func (s compiledSkills) items(keys []string, nested bool) []map[string]any {
	out := make([]map[string]any, 0, len(keys))
	for _, key := range keys {
		item := s.nodes[key]
		links := 0
		if item.parent != "" {
			links = 1
		}
		children := []map[string]any{}
		if nested {
			children = s.items(item.links, true)
		}
		out = append(out, map[string]any{"kwd": key, "title": item.title, "page_type": "skill", "outlinks": len(item.links), "inlinks": links, "children": children})
	}
	return out
}

func (a *DatasetArtifacts) Skills(ctx context.Context, key string, detail, probe bool) (any, error) {
	tree, err := a.skillSnapshot(ctx)
	if err != nil {
		return nil, err
	}
	total, roots := len(tree.nodes), tree.roots
	item, ok := tree.nodes[key]
	if probe && total == 0 || detail && !ok {
		return nil, missingCompilation("Skill not found")
	}
	current, err := a.skillSnapshot(ctx)
	if err != nil {
		return nil, err
	}
	if !reflect.DeepEqual(tree, current) {
		return nil, artifactConflict()
	}
	if detail {
		body, ok := item.row["content_with_weight"].(string)
		if !ok {
			return nil, errors.New("missing skill body")
		}
		return a.checked(map[string]any{"id": item.id, "kb_id": a.kb.ID, "kwd": key, "title": item.title, "content_md": body,
			"outlinks": item.links, "inlinks": artifactStrings(item.row["inlinks_kwd"]), "source_doc_ids": artifactStrings(item.row["source_doc_ids"])})
	}
	if key != "" {
		roots = nil
		if ok {
			roots = []string{key}
		}
		total = len(roots)
	}
	return a.checked(map[string]any{"kb_id": a.kb.ID, "tree": tree.items(roots, key == ""), "total": total, "can_delete": len(tree.nodes) > 0 && a.writable})
}

func (a *DatasetArtifacts) DeleteSkills(ctx context.Context, key string) (any, error) {
	if err := a.requireWrite(); err != nil {
		return nil, err
	}
	tree, err := a.skillSnapshot(ctx)
	if err != nil {
		return nil, err
	}
	if tree.hidden {
		return nil, missingCompilation("Skill not found")
	}
	selected := tree.roots
	parent := ""
	if key != "" {
		node, ok := tree.nodes[key]
		if !ok {
			return a.checked(map[string]any{"deleted": 0})
		}
		selected = []string{key}
		parent = node.parent
	}
	ids := []string{}
	var affected []map[string]any
	var collect func(string)
	collect = func(key string) {
		node := tree.nodes[key]
		ids = append(ids, node.id)
		affected = append(affected, node.row)
		for _, child := range node.links {
			collect(child)
		}
	}
	for _, root := range selected {
		collect(root)
	}
	if len(ids) == 0 {
		return a.checked(map[string]any{"deleted": 0})
	}
	err = a.mutateIndex(ctx, func(tx *gorm.DB, restore *[]map[string]any) error {
		if err := a.idle(tx, a.kb.SkillTaskID); err != nil {
			return err
		}
		now, err := a.skillSnapshot(ctx)
		if err != nil {
			return err
		}
		if !reflect.DeepEqual(tree, now) {
			return artifactConflict()
		}
		if parent != "" {
			group := tree.nodes[parent]
			*restore = append(*restore, group.row)
			remaining := slices.DeleteFunc(slices.Clone(group.links), func(k string) bool { return k == key })
			err = a.store.UpdateChunks(ctx, map[string]any{"id": group.id, "compile_kwd": "skill_all"},
				map[string]any{"outlinks_kwd": remaining, "outlinks_int": len(remaining)}, a.indexName(), a.kb.ID)
			if err != nil {
				return err
			}
		}
		*restore = append(*restore, affected...)
		n, err := a.store.DeleteChunks(ctx, map[string]any{"id": ids, "compile_kwd": "skill_all"}, a.indexName(), a.kb.ID)
		if err != nil {
			return err
		}
		if n != int64(len(ids)) {
			return artifactConflict()
		}
		after, err := a.skillSnapshot(ctx)
		if err != nil {
			return err
		}
		if len(after.nodes) != len(tree.nodes)-len(ids) || after.hidden {
			return artifactConflict()
		}
		for _, row := range affected {
			if _, exists := after.nodes[engineValue(row["kwd"])]; exists {
				return artifactConflict()
			}
		}
		if len(after.nodes) == 0 {
			return tx.Model(&entity.Knowledgebase{}).Where("tenant_id=? AND id=?", a.kb.TenantID, a.kb.ID).Updates(map[string]any{"skill_task_id": nil, "skill_task_finish_at": nil}).Error
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return map[string]any{"deleted": len(ids)}, nil
}
