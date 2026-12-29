package nlp

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"

	"multirag/internal/service/nav"
)

// Search ranks only authorized candidates. Projected centroids are normalized,
// so an exact dot product over the bounded tree gives cosine similarity without
// losing narrow scopes to an unfiltered top-k cutoff.
func (s *NavService) Search(ctx context.Context, tenant, dataset, query string, vector []float32, scope []string, topK int) ([]nav.NavHit, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if scope != nil && len(scope) == 0 {
		return []nav.NavHit{}, nil
	}
	query = strings.TrimSpace(query)
	if topK < 1 || query == "" && len(vector) == 0 {
		return nil, errors.New("invalid navigation search")
	}
	b, tree, err := s.published(ctx, tenant, dataset)
	if err != nil {
		return nil, err
	}
	allowed := make(map[string]bool)
	for _, id := range scope {
		if _, ok := b.names[id]; ok {
			allowed[id] = true
		}
	}
	if len(tree) == 0 || scope != nil && len(allowed) == 0 {
		return []nav.NavHit{}, s.validateRead(ctx, b)
	}
	if len(vector) == 0 && s.models != nil {
		vector, err = s.models.Embed(ctx, &b.kb, query, true)
		if err != nil {
			return nil, err
		}
	}
	if len(vector) > 0 {
		vector, err = navUnit(vector, 0)
		if err != nil {
			return nil, err
		}
	}
	hits := make([]nav.NavHit, 0, len(tree))
	for _, r := range tree {
		members := r.documents()
		if scope != nil {
			members = slices.DeleteFunc(slices.Clone(members), func(id string) bool { return !allowed[id] })
		}
		if len(members) == 0 {
			continue
		}
		h := nav.NavHit{Type: r.Type, Name: r.Name}
		if r.Type == nav.TypeNavDoc {
			h.DocID = r.DocID
		} else {
			h.DocIDs = members
			if len(members) != len(r.Members) {
				// A cluster title may describe a restricted sibling.
				h.Name = ""
			}
		}
		if len(vector) > 0 {
			if len(vector) != len(r.Vector) {
				return nil, errors.New("query and navigation embedding dimensions differ")
			}
			h.Score = navDot(vector, r.Vector)
			if h.Score < 0 {
				continue
			}
		} else {
			if !matchesNode(r, strings.ToLower(query)) {
				continue
			}
			h.Score = 1
		}
		hits = append(hits, h)
	}
	slices.SortFunc(hits, func(a, b nav.NavHit) int {
		return cmp.Or(cmp.Compare(b.Score, a.Score), cmp.Compare(a.DocID, b.DocID), cmp.Compare(a.Name, b.Name), cmp.Compare(strings.Join(a.DocIDs, ","), strings.Join(b.DocIDs, ",")))
	})
	if err := s.validateRead(ctx, b); err != nil {
		return nil, err
	}
	return hits[:min(len(hits), topK)], nil
}

func matchesNode(row navRecord, term string) bool {
	return strings.Contains(strings.ToLower(row.Name), term) || strings.Contains(strings.ToLower(row.Description), term)
}

func (s *NavService) chapters(ctx context.Context, b navSnapshot, docs []string, term string) (map[string][]string, error) {
	hits := map[string][]string{}
	if len(docs) == 0 {
		return hits, nil
	}
	// The SQL document snapshot retains template kinds and graph source fields
	// even if the selected engine has no dedicated knowledge graph columns.
	rows, err := s.db.WithContext(ctx).Table("knowledge_compile_docs").
		Select("doc_id,products").Where("tenant_id=? AND dataset_id=? AND revision<=? AND doc_id IN ?", b.tenant.ID, b.kb.ID, b.revision, docs).Rows()
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var doc, raw string
		if err := rows.Scan(&doc, &raw); err != nil {
			return nil, err
		}
		var products []map[string]any
		if err := json.Unmarshal([]byte(raw), &products); err != nil {
			return nil, err
		}
		for _, r := range products {
			if r["tenant_id"] != b.tenant.ID || r["kb_id"] != b.kb.ID || r["doc_id"] != doc || r["scope_kwd"] != "doc" || r["available_int"] != float64(0) {
				return nil, errNavigationChanged
			}
			var name, description string
			content, _ := r["content_with_weight"].(string)
			switch r["kc_kind"] {
			case "entity":
				var entity struct{ Name, Description string }
				if err := json.Unmarshal([]byte(content), &entity); err != nil {
					return nil, err
				}
				name, description = entity.Name, entity.Description
			case "summary", "root":
				if r["compilation_template_kind_kwd"] != "tree" {
					continue
				}
				name, _ = r["kc_title"].(string)
				description = content
			default:
				continue
			}
			name = strings.ToLower(strings.TrimSpace(name))
			if name != "" && name != "-1" && (strings.Contains(name, term) || strings.Contains(strings.ToLower(description), term)) && !slices.Contains(hits[doc], name) {
				hits[doc] = append(hits[doc], name)
			}
		}
	}
	return hits, rows.Err()
}

func (s *NavService) ListClusters(ctx context.Context, tenant, dataset, keywords string, page, pageSize int) ([]nav.NavNode, int64, error) {
	return s.list(ctx, tenant, dataset, "", keywords, page, pageSize)
}

func (s *NavService) ListChildren(ctx context.Context, tenant, dataset, name, keywords string, page, pageSize int) ([]nav.NavNode, int64, error) {
	name = strings.TrimSpace(name)
	if name == "" || name == navRoot {
		return nil, 0, errors.New("cluster name required")
	}
	return s.list(ctx, tenant, dataset, name, keywords, page, pageSize)
}

func (s *NavService) list(ctx context.Context, tenant, dataset, parent, keywords string, page, pageSize int) ([]nav.NavNode, int64, error) {
	if page < 0 || pageSize <= 0 || pageSize > navReadLimit {
		return nil, 0, errors.New("invalid navigation page")
	}
	b, rows, err := s.published(ctx, tenant, dataset)
	if err != nil {
		return nil, 0, err
	}
	term := strings.ToLower(strings.TrimSpace(keywords))
	var docs []string
	links := map[string]string{}
	for _, row := range rows {
		if row.Type == nav.TypeNavDoc {
			docs = append(docs, row.DocID)
		} else {
			links[row.Name] = row.Parent
		}
	}
	if parent != "" && links[parent] == "" {
		return []nav.NavNode{}, 0, s.validateRead(ctx, b)
	}
	var chapters map[string][]string
	if parent == "" && term != "" {
		chapters, err = s.chapters(ctx, b, docs, term)
		if err != nil {
			return nil, 0, err
		}
	}
	ancestors := map[string]bool{}
	direct := map[string]bool{}
	if term != "" && parent == "" {
		for _, row := range rows {
			if row.Type != nav.TypeNavDoc || !matchesNode(row, term) && len(chapters[row.DocID]) == 0 {
				continue
			}
			if _, found := links[row.Parent]; found {
				direct[row.Parent] = true
			}
			for cursor := row.Parent; cursor != "" && cursor != navRoot && !ancestors[cursor]; cursor = links[cursor] {
				ancestors[cursor] = true
			}
		}
	}
	items := make([]nav.NavNode, 0)
	var total int64
	for _, row := range rows {
		if parent != "" && row.Parent != parent || parent == "" && term == "" && row.Parent != navRoot {
			continue
		}
		cluster := row.Type == nav.TypeNavCluster
		node := nav.NavNode{Type: "doc", DocID: row.DocID, Description: row.Description, Name: row.Name, Parent: row.Parent, DocCount: len(row.documents())}
		match := matchesNode(row, term)
		if cluster {
			if term != "" && (parent == "" && !ancestors[row.Name] || parent != "" && !match) {
				continue
			}
			node.Type = "cluster"
			node.HasChildren = true
			total++
		} else if term != "" {
			found := chapters[row.DocID]
			if !match && len(found) == 0 {
				continue
			}
			node.Matched = true
			node.MatchedChapters = found
			switch {
			case match && len(found) > 0:
				node.MatchKind = nav.MatchKindBoth
			case match:
				node.MatchKind = nav.MatchKindDoc
			default:
				node.MatchKind = nav.MatchKindChapter
			}
		}
		items = append(items, node)
	}
	if parent != "" {
		total = int64(len(items))
	} else if term != "" {
		total = int64(len(direct))
	}
	slices.SortFunc(items, func(a, b nav.NavNode) int {
		return cmp.Or(cmp.Compare(a.Type, b.Type), cmp.Compare(a.Name, b.Name), cmp.Compare(a.DocID, b.DocID))
	})
	if err := s.validateRead(ctx, b); err != nil {
		return nil, 0, err
	}
	start := min(min(page, navReadLimit)*pageSize, len(items))
	return items[start:min(start+pageSize, len(items))], total, nil
}
