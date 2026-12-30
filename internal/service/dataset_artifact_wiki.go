package service

import (
	"cmp"
	"context"
	"errors"
	"math"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"

	"gorm.io/gorm"

	"multirag/internal/entity/models"
	knowledgecompile "multirag/internal/ingestion/knowledge_compile"
)

type artifactPage struct {
	kind, slug, id, title, topic, summary string
	links                                 []string
	row                                   map[string]any
}

func (p artifactPage) key() string { return p.kind + "/" + p.slug }
func (p artifactPage) payload(detail, write bool) map[string]any {
	item := map[string]any{"id": p.id, "slug": p.slug, "page_type": p.kind, "title": p.title, "summary": p.summary, "topic": p.topic}
	if detail {
		item["content_md_rendered"] = p.row["content_with_weight"]
		item["outlinks"] = p.links
		item["entity_names"] = artifactStrings(p.row["kc_entity_names"])
		item["related_kb_pages"] = artifactStrings(p.row["kc_related_kb_pages"])
		item["source_chunk_ids"] = artifactStrings(p.row["source_chunk_ids"])
		item["source_doc_ids"] = artifactStrings(p.row["source_doc_ids"])
		item["can_edit"] = write
	}
	return item
}

func (a *DatasetArtifacts) wikiPages(ctx context.Context) ([]artifactPage, error) {
	if err := a.publication(ctx); err != nil {
		return nil, err
	}
	pages := []artifactPage{}
	unique := map[string]string{}
	keys := map[string]bool{}
	for _, row := range a.pub.Rows {
		kind, slug := knowledgecompile.WikiIdentity(row)
		if kind == "" || !a.visible(row) {
			continue
		}
		p := artifactPage{kind: kind, slug: slug, id: knowledgecompile.WikiFileID(a.kb.TenantID, a.kb.ID, kind, slug),
			title: cmp.Or(artifactText(row, "kc_title"), slug), topic: artifactText(row, "kc_topic"), summary: artifactText(row, "kc_summary"),
			row: row, links: []string{},
		}
		if slug == "" || keys[p.key()] {
			return nil, artifactConflict()
		}
		keys[p.key()] = true
		if _, found := unique[slug]; found {
			unique[slug] = ""
		} else {
			unique[slug] = p.key()
		}
		pages = append(pages, p)
	}
	// The compiler may emit bare internal links. Only infer their target if
	// it identifies exactly one visible page. HTTP keys remain typed.
	for i, p := range pages {
		seen := map[string]bool{}
		for _, key := range artifactStrings(p.row["kc_outlinks"]) {
			if !keys[key] {
				key = unique[key]
			}
			if key != "" && key != p.key() && !seen[key] {
				pages[i].links = append(pages[i].links, key)
				seen[key] = true
			}
		}
	}
	slices.SortFunc(pages, func(a, b artifactPage) int {
		return cmp.Or(cmp.Compare(a.kind, b.kind), cmp.Compare(a.title, b.title), cmp.Compare(a.id, b.id))
	})
	return pages, nil
}

func artifactWindow[T any](items []T, page, size int) map[string]any {
	start := min((page-1)*size, len(items))
	return map[string]any{"items": items[start : start+min(size, len(items)-start)], "total": len(items)}
}

func (a *DatasetArtifacts) WikiList(ctx context.Context, page, size int, kind, topic string, probe bool) (any, error) {
	pages, err := a.wikiPages(ctx)
	if err != nil {
		return nil, err
	}
	kind, topic = strings.TrimSpace(kind), strings.TrimSpace(topic)
	out := []map[string]any{}
	for _, p := range pages {
		if (kind == "" || kind == p.kind) && (topic == "" || topic == p.topic) {
			out = append(out, p.payload(false, false))
			if probe {
				break
			}
		}
	}
	if probe && len(out) == 0 {
		return nil, missingCompilation("Wiki page not found")
	}
	return a.checked(artifactWindow(out, page, size))
}

func (a *DatasetArtifacts) WikiTopics(ctx context.Context, page, size int) (any, error) {
	pages, err := a.wikiPages(ctx)
	if err != nil {
		return nil, err
	}
	type entry struct {
		Topic     string `json:"topic"`
		Title     string `json:"title"`
		Slug      string `json:"slug"`
		PageCount int    `json:"page_count"`
	}
	counts := map[string]int{}
	landing := map[string]artifactPage{}
	for _, p := range pages {
		if strings.TrimSpace(p.topic) == "" {
			continue
		}
		switch p.kind {
		case "concept", "entity":
			counts[p.topic]++
		case "topic":
			// wikiPages only returns articles with visible sources. A topic
			// article can itself be the folder's entire published contents.
			counts[p.topic]++
			if existing, ok := landing[p.topic]; !ok || p.id < existing.id {
				landing[p.topic] = p
			}
		}
	}
	entries := []entry{}
	for topic, n := range counts {
		p := landing[topic]
		entries = append(entries, entry{topic, cmp.Or(p.title, topic), cmp.Or(p.slug, topic), n})
	}
	slices.SortFunc(entries, func(a, b entry) int {
		return cmp.Or(cmp.Compare(b.PageCount, a.PageCount),
			cmp.Compare(strings.ToLower(a.Title), strings.ToLower(b.Title)), cmp.Compare(a.Topic, b.Topic))
	})
	return a.checked(artifactWindow(entries, page, size))
}

func (a *DatasetArtifacts) pageEmbedding(ctx context.Context, text string) ([]float32, error) {
	model, err := IngestionEmbeddingModel(ctx, a.db, &a.kb)
	if err != nil {
		return nil, err
	}
	data, err := model.Embed(ctx, []string{text})
	if err != nil {
		return nil, err
	}
	values, err := models.EmbeddingVectors(data, 1)
	if err != nil {
		return nil, err
	}
	vector := make([]float32, len(values[0]))
	for i, v := range values[0] {
		vector[i] = float32(v)
	}
	return vector, nil
}

func (a *DatasetArtifacts) WikiPage(ctx context.Context, kind, slug string, edit *knowledgecompile.WikiEdit) (any, error) {
	for _, part := range strings.Split(kind+"/"+slug, "/") {
		if strings.TrimSpace(part) == "" || part == "." || part == ".." || strings.Contains(part, "\\") || strings.IndexFunc(part, unicode.IsControl) >= 0 {
			return nil, artifactInvalid("Invalid Wiki page path")
		}
	}
	if edit != nil {
		if err := a.requireWrite(); err != nil {
			return nil, err
		}
		if err := a.idle(a.db, a.kb.WikiTaskID); err != nil {
			return nil, err
		}
		if strings.TrimSpace(edit.Content) == "" || utf8.RuneCountInString(edit.Content) > 2_000_000 || utf8.RuneCountInString(edit.Title) > 512 || utf8.RuneCountInString(edit.Comments) > 4096 {
			return nil, invalidCompilation("Invalid Wiki edit")
		}
	}
	pages, err := a.wikiPages(ctx)
	if err != nil {
		return nil, err
	}
	for _, p := range pages {
		if p.kind != kind || p.slug != slug {
			continue
		}
		if edit == nil {
			return a.checked(p.payload(true, a.writable))
		}
		edit.Author = a.user
		updated, err := knowledgecompile.EditWikiPage(ctx, a.db, a.store, &a.kb, *a.pub, artifactText(p.row, "id"), *edit, a.pageEmbedding, func(tx *gorm.DB) error {
			if err := a.recheck(tx, true); err != nil {
				return err
			}
			return a.idle(tx, a.kb.WikiTaskID)
		})
		if errors.Is(err, knowledgecompile.ErrPublicationChanged) {
			return nil, artifactConflict()
		}
		if err != nil {
			return nil, err
		}
		// Read the committed publication, including normalized typed links.
		a.pub = nil
		current, err := a.wikiPages(ctx)
		if err != nil {
			return nil, err
		}
		for _, item := range current {
			if item.id == p.id && item.row["id"] == updated["id"] {
				return a.checked(item.payload(true, true))
			}
		}
		return nil, artifactConflict()
	}
	return nil, missingCompilation("Wiki page not found")
}

func rankWikiPages(pages []artifactPage, query string) []artifactPage {
	terms := strings.FieldsFunc(query, func(r rune) bool { return !unicode.IsLetter(r) && !unicode.IsDigit(r) && r != '_' })
	if len(terms) == 0 {
		terms = []string{query}
	}
	slices.Sort(terms)
	terms = slices.Compact(terms)
	type rated struct {
		page   artifactPage
		exact  int
		score  float64
		length int
		counts map[string]int
	}
	var ranked []rated
	frequencies := map[string]int{}
	length := 0
	for _, p := range pages {
		aliases := artifactStrings(p.row["kc_entity_names"])
		text := strings.ToLower(strings.Join([]string{p.title, p.key(), strings.Join(aliases, " "), p.summary}, " "))
		r := rated{page: p, length: utf8.RuneCountInString(text), counts: map[string]int{}}
		length += r.length
		if strings.EqualFold(query, p.title) {
			r.exact = 2
		} else if slices.ContainsFunc(aliases, func(v string) bool { return strings.EqualFold(query, v) }) {
			r.exact = 1
		}
		for _, term := range terms {
			if count := strings.Count(text, term); count > 0 {
				r.counts[term] = count
				frequencies[term]++
			}
		}
		if len(r.counts) > 0 {
			ranked = append(ranked, r)
		}
	}
	avg := float64(max(length, 1)) / float64(max(len(pages), 1))
	for i, r := range ranked {
		norm := 1.2 * (.25 + .75*float64(r.length)/avg)
		for _, term := range terms {
			n, df := float64(r.counts[term]), float64(frequencies[term])
			ranked[i].score += math.Log1p((float64(len(pages))-df+.5)/(df+.5)) * n * 2.2 / (n + norm)
		}
	}
	slices.SortStableFunc(ranked, func(a, b rated) int { return cmp.Or(cmp.Compare(b.exact, a.exact), cmp.Compare(b.score, a.score)) })
	seeds := make([]artifactPage, len(ranked))
	for i, r := range ranked {
		seeds[i] = r.page
	}
	return seeds
}

func (a *DatasetArtifacts) WikiGraph(ctx context.Context, node, keywords string, limit int) (any, error) {
	pages, err := a.wikiPages(ctx)
	if err != nil {
		return nil, err
	}
	limit = max(1, min(1024, limit))
	lookup := map[string]artifactPage{}
	for _, p := range pages {
		lookup[p.key()] = p
	}
	slices.SortStableFunc(pages, func(a, b artifactPage) int {
		return cmp.Or(cmp.Compare(len(b.links), len(a.links)), cmp.Compare(a.id, b.id))
	})
	node, keywords = strings.TrimSpace(node), strings.ToLower(strings.TrimSpace(keywords))
	seeds := pages
	if node != "" {
		seeds = nil
		if p, ok := lookup[node]; ok {
			seeds = []artifactPage{p}
		}
	} else if keywords != "" {
		seeds = rankWikiPages(pages, keywords)
	}
	selected := map[string]bool{}
	var entries []artifactPage
	for _, p := range seeds[:min(limit, len(seeds))] {
		if (keywords != "" || node != "") && len(p.links) == 0 {
			continue
		}
		for _, key := range append([]string{p.key()}, p.links...) {
			if len(entries) == limit {
				break
			}
			if !selected[key] {
				selected[key] = true
				entries = append(entries, lookup[key])
			}
		}
	}
	edges := []map[string]any{}
	linked := map[string]bool{}
	for _, p := range entries {
		for _, target := range p.links {
			if !selected[target] {
				continue
			}
			linked[p.key()], linked[target] = true, true
			q := lookup[target]
			edges = append(edges, map[string]any{"from_type": p.kind, "from": p.slug, "to_type": q.kind, "to": q.slug})
		}
	}
	nodes := []map[string]any{}
	for _, p := range entries {
		if linked[p.key()] {
			nodes = append(nodes, map[string]any{"slug": p.slug, "name": p.title, "aliases": artifactStrings(p.row["kc_entity_names"]),
				"description": p.summary, "type": p.kind, "weight": len(p.links), "source_chunk_ids": artifactStrings(p.row["source_chunk_ids"])})
		}
	}
	return a.checked(map[string]any{"entities": nodes, "relations": edges})
}
