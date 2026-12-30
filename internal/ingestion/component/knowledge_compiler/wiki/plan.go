package wiki

import (
	"errors"
	"fmt"
	"slices"
	"sort"

	"multirag/internal/ingestion/component/knowledge_compiler/common"
)

// A candidate's identity is independent of the planner and of the order in
// which the model happened to return its facts.
type candidate struct {
	page    wikiPlanPage
	entity  *wikiEntity
	concept *wikiConcept
}

func (page wikiPlanPage) key() string { return page.PageType + "/" + page.Slug }

// Merge explicit aliases only inside one category. A later mention can join
// two previously disjoint groups. Keep the first canonical spelling.
func canonicalEntities(items []wikiEntity) []wikiEntity {
	type key struct{ kind, name string }
	aliases := map[key]int{}
	groups := make([]wikiEntity, 0, len(items))
	for _, item := range items {
		kind := normKey(item.Type)
		indexes := []int{}
		for _, name := range mergeStrings([]string{item.Name}, item.Aliases) {
			if pos, ok := aliases[key{kind, normKey(name)}]; ok && !slices.Contains(indexes, pos) {
				indexes = append(indexes, pos)
			}
		}
		if len(indexes) == 0 {
			indexes = append(indexes, len(groups))
			groups = append(groups, item)
		}
		sort.Ints(indexes)
		first := &groups[indexes[0]]
		merge := func(next wikiEntity) {
			first.Aliases = mergeStrings(first.Aliases, mergeStrings([]string{next.Name}, next.Aliases))
			first.SourceChunkIDs = mergeStrings(first.SourceChunkIDs, next.SourceChunkIDs)
		}
		for _, pos := range indexes[1:] {
			merge(groups[pos])
			groups[pos] = wikiEntity{}
		}
		merge(item)
		first.Aliases = slices.DeleteFunc(first.Aliases, func(name string) bool { return normKey(name) == normKey(first.Name) })
		for _, name := range mergeStrings([]string{first.Name}, first.Aliases) {
			aliases[key{kind, normKey(name)}] = indexes[0]
		}
	}
	return slices.DeleteFunc(groups, func(e wikiEntity) bool { return e.Name == "" })
}

func candidates(ex wikiExtract) []candidate {
	var out []candidate
	seen := map[string]bool{}
	add := func(c candidate) {
		page := &c.page
		page.Action = "CREATE"
		if seen[page.key()] {
			var kind string
			if c.entity != nil {
				kind = normKey(c.entity.Type)
			}
			page.Slug += "-" + common.StableRowID(page.key(), normKey(page.Title), kind)[:12]
		}
		seen[page.key()] = true
		out = append(out, c)
	}
	for _, e := range ex.Entities {
		kind := firstNonEmpty(e.Type, "unknown")
		add(candidate{entity: &e, page: wikiPlanPage{
			Slug: slugify(kind) + "/" + slugify(e.Name), Title: e.Name, PageType: "entity",
			EntityNames: mergeStrings([]string{e.Name}, e.Aliases), SourceChunkIDs: e.SourceChunkIDs,
		}})
	}
	for _, c := range ex.Concepts {
		add(candidate{concept: &c, page: wikiPlanPage{
			Slug: slugify(c.Term), Title: c.Term, PageType: "concept", EntityNames: []string{c.Term}, SourceChunkIDs: c.SourceChunkIDs,
		}})
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].page.key() < out[j].page.key() })
	return out
}

func (p *wikiPipeline) articles(mode string, old, next *compileState) (wikiPlan, error) {
	choices := candidates(p.reduced)
	if len(choices) == 0 {
		return wikiPlan{}, nil
	}
	pages := make([]wikiPlanPage, 0, len(choices))
	if mode == "entity" {
		for _, c := range choices {
			pages = append(pages, c.page)
		}
	} else {
		groups, err := p.communities(choices, old, next)
		if err != nil {
			return wikiPlan{}, err
		}
		for i, group := range groups {
			if err := p.ctx.Err(); err != nil {
				return wikiPlan{}, err
			}
			proposed, err := p.topicPages(group, i+1, len(groups), old, next)
			if err != nil {
				return wikiPlan{}, err
			}
			pages = append(pages, proposed...)
		}
	}
	used := map[string]bool{}
	for i := range pages {
		page := &pages[i]
		if used[page.key()] {
			page.Slug += "-" + common.StableRowID(page.key(), mustJSON(page.EntityNames))[:12]
			if used[page.key()] {
				return wikiPlan{}, errors.New("wiki: duplicate article identity")
			}
		}
		used[page.key()] = true
	}
	p.bindFacts(pages)
	return wikiPlan{Pages: pages}, nil
}

// Only comparable model vectors participate in clustering. Keep neighborhoods
// small. A known relationship also allows the planner to consider distant terms.
func (p *wikiPipeline) communities(items []candidate, old, next *compileState) ([][]candidate, error) {
	keys := make([]string, len(items))
	var missing, texts []string
	for i, item := range items {
		keys[i] = common.StableRowID(p.param.EmbeddingModel, item.page.key(), item.page.Title)
		if v := old.Vectors[keys[i]]; len(v) > 0 {
			next.Vectors[keys[i]] = v
			continue
		}
		missing = append(missing, keys[i])
		texts = append(texts, item.page.Title)
	}
	for len(missing) > 0 {
		n := min(64, len(missing))
		vectors, err := common.Encode(p.ctx, p.deps.Embed, texts[:n])
		if err != nil {
			return nil, err
		}
		for i, k := range missing[:n] {
			next.Vectors[k] = vectors[i]
		}
		missing, texts = missing[n:], texts[n:]
	}
	edges := map[[2]string]bool{}
	for _, r := range p.reduced.Relations {
		a, b := normKey(r.From), normKey(r.To)
		edges[[2]string{a, b}] = true
		edges[[2]string{b, a}] = true
	}
	type cluster struct {
		members []int
		tokens  int
	}
	groups := make([]cluster, 0)
	for i, c := range items {
		if err := p.ctx.Err(); err != nil {
			return nil, err
		}
		v := next.Vectors[keys[i]]
		if len(v) != len(next.Vectors[keys[0]]) {
			return nil, errors.New("wiki: inconsistent topic embeddings")
		}
		size := common.EstimateTokens(mustJSON(c.page))
		best, score := -1, -1.0
		for k, g := range groups {
			if len(g.members) >= 12 || size+g.tokens > wikiPlanTokenBudget {
				continue
			}
			for _, j := range g.members {
				other := next.Vectors[keys[j]]
				dot := 0.0
				for idx, x := range v {
					dot += float64(x) * float64(other[idx])
				}
				if n := l2Norm32(v) * l2Norm32(other); n > 0 {
					dot /= n
				}
				linked := edges[[2]string{normKey(c.page.Title), normKey(items[j].page.Title)}]
				if linked {
					dot++
				}
				if (linked || dot >= 0.72) && dot > score {
					best, score = k, dot
				}
			}
		}
		if best < 0 {
			best = len(groups)
			groups = append(groups, cluster{})
		}
		groups[best].members = append(groups[best].members, i)
		groups[best].tokens += size
	}
	result := make([][]candidate, len(groups))
	for i, g := range groups {
		for _, idx := range g.members {
			result[i] = append(result[i], items[idx])
		}
	}
	return result, nil
}

func (p *wikiPipeline) topicPages(group []candidate, index, total int, old, next *compileState) ([]wikiPlanPage, error) {
	batch := wikiExtract{}
	var stamps []string
	var first string
	for _, item := range group {
		if item.entity != nil {
			batch.Entities = append(batch.Entities, *item.entity)
		} else {
			batch.Concepts = append(batch.Concepts, *item.concept)
		}
		for _, id := range item.page.SourceChunkIDs {
			if first == "" || id < first {
				first = id
			}
			stamps = append(stamps, next.Chunks[id].Stamp)
		}
	}
	// As for the writer, resolve the model from a contributing source.
	// An unrelated document must not change another community's planner.
	planner := p
	if p.owners != nil {
		owner, ok := p.owners[first]
		if !ok {
			return nil, errors.New("wiki: topic missing source")
		}
		planner = owner.pipeline(p.ctx)
		planner.docID = p.datasetID
	}
	key := common.StableRowID(planner.llmID, mustJSON(batch), mustJSON(stamps))
	plans := old.Topics[key]
	if len(plans) == 0 {
		plan, err := planner.runPlanBatch(batch, index, total)
		if err != nil {
			return nil, err
		}
		plans = plan.Pages
	}
	next.Topics[key] = plans
	var pages []wikiPlanPage
	assigned := map[string]bool{}
	for _, suggestion := range plans {
		names := suggestion.EntityNames
		if len(names) == 0 {
			names = []string{suggestion.Title}
		}
		selected := normalizedStringSet(names)
		var members []candidate
		for _, item := range group {
			if assigned[item.page.key()] || !intersectsNormalized(selected, item.page.EntityNames) {
				continue
			}
			assigned[item.page.key()] = true
			members = append(members, item)
		}
		if len(members) == 0 {
			continue
		}
		// Neither provenance, links nor update actions come from the model.
		page := wikiPlanPage{Action: "CREATE", PageType: "topic", Title: suggestion.Title, Slug: slugify(suggestion.Title), Topic: suggestion.Topic, Lead: suggestion.Lead, Sections: suggestion.Sections}
		if len(members) == 1 && suggestion.PageType != "topic" {
			page.Slug = members[0].page.Slug
			page.PageType = members[0].page.PageType
		}
		for _, member := range members {
			page.EntityNames = mergeStrings(page.EntityNames, member.page.EntityNames)
			page.SourceChunkIDs = mergeStrings(page.SourceChunkIDs, member.page.SourceChunkIDs)
		}
		pages = append(pages, page)
	}
	if len(pages) == 0 {
		return nil, errors.New("wiki: topic planner returned no grounded pages")
	}
	for _, item := range group {
		if !assigned[item.page.key()] {
			pages = append(pages, item.page)
		}
	}
	return pages, nil
}

func (p *wikiPipeline) bindFacts(pages []wikiPlanPage) {
	names := map[string][]*wikiPlanPage{}
	for i := range pages {
		page := &pages[i]
		for name := range normalizedStringSet(page.EntityNames) {
			names[name] = append(names[name], page)
		}
	}
	matches := func(name string, ids []string) []*wikiPlanPage {
		found := names[normKey(name)]
		if len(found) < 2 {
			return found
		}
		var hits []*wikiPlanPage
		for _, page := range found {
			if slices.ContainsFunc(ids, func(id string) bool { return slices.Contains(page.SourceChunkIDs, id) }) {
				hits = append(hits, page)
			}
		}
		return hits
	}
	for _, c := range p.reduced.Claims {
		for _, page := range matches(c.Subject, c.SourceChunkIDs) {
			page.Facts = append(page.Facts, wikiEvidenceItem{Statement: c.Statement, Subject: c.Subject, Confidence: c.Confidence, ChunkIDs: c.SourceChunkIDs})
		}
	}
	for _, r := range p.reduced.Relations {
		left, right := matches(r.From, r.SourceChunkIDs), matches(r.To, r.SourceChunkIDs)
		for _, a := range left {
			for _, b := range right {
				if a == b {
					continue
				}
				a.RelatedKB = mergeStrings(a.RelatedKB, []string{b.key()})
				b.RelatedKB = mergeStrings(b.RelatedKB, []string{a.key()})
				for _, page := range []*wikiPlanPage{a, b} {
					page.Facts = append(page.Facts, wikiEvidenceItem{Statement: fmt.Sprintf("%s %s %s", r.From, r.Type, r.To), Subject: page.Title, Confidence: "explicit", ChunkIDs: r.SourceChunkIDs})
				}
			}
		}
	}
	for i := range pages {
		page := &pages[i]
		page.SourceChunkIDs = mergeStrings(page.SourceChunkIDs, collectWikiEvidenceChunkIDs(page.Facts))
		sort.Strings(page.SourceChunkIDs)
		sort.Strings(page.RelatedKB)
		if page.Topic != "" {
			continue
		}
		counts := map[string]int{}
		best := 0
		page.Topic = "General"
		for _, id := range page.SourceChunkIDs {
			for _, name := range p.topics[id] {
				if normKey(lastPathSlug(name)) == normKey(page.Title) {
					continue
				}
				counts[name]++
				if counts[name] > best || (counts[name] == best && name > page.Topic) {
					best = counts[name]
					page.Topic = name
				}
			}
		}
	}
}
