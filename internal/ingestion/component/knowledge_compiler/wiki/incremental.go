package wiki

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"sort"
	"strings"

	"multirag/internal/ingestion/component/knowledge_compiler/common"
)

// Source is one authorized document with the resolved Wiki template and models.
type Source struct {
	TemplateID string
	Deps       common.Deps
	Param      common.Param
	Inputs     common.Inputs
}

// Result keeps private evidence separate from searchable pages. State is saved
// only when the owner has successfully published Products and Retained together.
type Result struct {
	State    string
	Products []common.Product
	Retained []map[string]any
}

type chunkEvidence struct {
	Stamp   string
	Extract wikiExtract
}

type compileState struct {
	TenantID, DatasetID, Mode string
	Chunks                    map[string]chunkEvidence
	Pages                     map[string]string
	Vectors                   map[string][]float32
	Topics                    map[string][]wikiPlanPage
}

func newState(tenant, dataset, mode string) *compileState {
	return &compileState{
		TenantID: tenant, DatasetID: dataset, Mode: mode,
		Chunks: map[string]chunkEvidence{}, Pages: map[string]string{},
		Vectors: map[string][]float32{}, Topics: map[string][]wikiPlanPage{},
	}
}

func (s Source) config() map[string]any {
	config, _ := s.Inputs.VariantSpecific["parser_config"].(map[string]any)
	return config
}

func (s Source) pipeline(ctx context.Context) *wikiPipeline {
	return &wikiPipeline{ctx: ctx, deps: s.Deps, param: s.Param, inputs: s.Inputs, docID: s.Inputs.DocID, tenantID: s.Deps.TenantID,
		datasetID: s.Deps.DatasetID, llmID: firstNonEmpty(s.Inputs.LLMID, s.Param.LLMID), topics: map[string][]string{}}
}

// A single MAP call may contain many chunks. Attribute each item only to
// the actual cited chunks so removing a neighbor cannot reintroduce its facts.
func (e wikiExtract) contribution(id string) wikiExtract {
	result := wikiExtract{Topics: e.Topics}
	for _, v := range e.Entities {
		if slices.Contains(v.SourceChunkIDs, id) {
			v.SourceChunkIDs = []string{id}
			result.Entities = append(result.Entities, v)
		}
	}
	for _, v := range e.Concepts {
		if slices.Contains(v.SourceChunkIDs, id) {
			v.SourceChunkIDs = []string{id}
			result.Concepts = append(result.Concepts, v)
		}
	}
	for _, v := range e.Claims {
		if slices.Contains(v.SourceChunkIDs, id) {
			v.SourceChunkIDs = []string{id}
			result.Claims = append(result.Claims, v)
		}
	}
	for _, v := range e.Relations {
		if slices.Contains(v.SourceChunkIDs, id) {
			v.SourceChunkIDs = []string{id}
			result.Relations = append(result.Relations, v)
		}
	}
	return result
}

func validateSources(sources []Source) (string, error) {
	mode := ""
	first := sources[0]
	for i, s := range sources {
		if s.Deps.TenantID == "" || s.Deps.DatasetID == "" || s.Deps.TenantID != first.Deps.TenantID || s.Deps.DatasetID != first.Deps.DatasetID ||
			s.Inputs.DocID == "" || s.TemplateID == "" || len(s.Inputs.Chunks) == 0 || s.Param.EmbeddingModel != first.Param.EmbeddingModel ||
			(i > 0 && sources[i-1].Inputs.DocID == s.Inputs.DocID) {
			return "", errors.New("wiki: invalid source or model scope")
		}
		selected, err := common.TemplateMode(s.config())
		if err != nil {
			return "", err
		}
		if mode != "" && mode != selected {
			return "", errors.New("wiki: mixed modes in one dataset")
		}
		mode = selected
	}
	return mode, nil
}

type extraction struct {
	pipeline *wikiPipeline
	chunks   []common.Chunk
	evidence wikiExtract
}

func (p *wikiPipeline) extractChanges(sources []Source, old, next *compileState) (map[string]Source, error) {
	owners := map[string]Source{}
	var batches []*extraction
	var jobs []common.CompilerJob
	for _, s := range sources {
		cfg, err := json.Marshal(s.config())
		if err != nil {
			return nil, err
		}
		pipeline := s.pipeline(p.ctx)
		scope := common.StableRowID(p.tenantID, p.datasetID, next.Mode, s.Inputs.DocID, s.TemplateID, string(cfg), pipeline.llmID, s.Param.EmbeddingModel, s.Param.Language)
		var missing []common.Chunk
		for _, ch := range s.Inputs.Chunks {
			if err := p.ctx.Err(); err != nil {
				return nil, err
			}
			value := firstNonEmpty(ch.Text, ch.Content)
			if ch.ID == "" || strings.TrimSpace(ch.ID) != ch.ID || value == "" || owners[ch.ID].TemplateID != "" {
				return nil, errors.New("wiki: empty or duplicate chunk")
			}
			ch.Meta = map[string]any{"doc_id": s.Inputs.DocID}
			p.inputs.Chunks = append(p.inputs.Chunks, ch)
			owners[ch.ID] = s
			stamp := common.StableRowID(scope, ch.ID, value)
			prior := old.Chunks[ch.ID]
			if prior.Stamp != stamp {
				prior = chunkEvidence{Stamp: stamp}
				missing = append(missing, ch)
			}
			next.Chunks[ch.ID] = prior
		}
		for _, batch := range common.PackBatches(missing, 4096, s.Deps.Tokenizer) {
			work := &extraction{pipeline: pipeline, chunks: batch}
			batches = append(batches, work)
			jobs = append(jobs, func() error {
				result, err := work.pipeline.mapBatch(work.chunks)
				work.evidence = result
				return err
			})
		}
	}
	if err := common.SubmitCompilerJobs(p.ctx, jobs); err != nil {
		return nil, err
	}
	for _, work := range batches {
		for _, ch := range work.chunks {
			item := next.Chunks[ch.ID]
			item.Extract = work.evidence.contribution(ch.ID)
			next.Chunks[ch.ID] = item
		}
	}
	sort.Slice(p.inputs.Chunks, func(i, j int) bool { return p.inputs.Chunks[i].ID < p.inputs.Chunks[j].ID })
	for _, ch := range p.inputs.Chunks {
		item := next.Chunks[ch.ID]
		p.mapExtracts = append(p.mapExtracts, item.Extract)
		p.topics[ch.ID] = item.Extract.Topics
	}
	p.reduced = reduceExtracts(p.mapExtracts)
	return owners, nil
}

// Only published rows are authoritative for the current prose and vectors.
// Edits replace the physical page and may already have removed its sections.
func previousPages(next *compileState, published []map[string]any) (map[string][]map[string]any, error) {
	pages := map[string][]map[string]any{}
	parents := map[string]string{}
	for _, row := range published {
		if row["compile_kwd"] != "wiki_page" || row["tenant_id"] != next.TenantID || row["kb_id"] != next.DatasetID ||
			row["doc_id"] != next.DatasetID || firstString(row["id"]) == "" {
			return nil, errors.New("wiki: unrelated publication")
		}
		if row["kc_kind"] != "page" {
			continue
		}
		key := firstString(row["kc_page_type"]) + "/" + firstString(row["kc_slug"])
		if len(pages[key]) > 0 {
			return nil, errors.New("wiki: duplicate published page")
		}
		parents[firstString(row["id"])] = key
		pages[key] = []map[string]any{row}
	}
	for _, row := range published {
		if row["kc_kind"] == "page" {
			continue
		}
		key := parents[firstString(row["parent_kwd"])]
		if key == "" || row["kc_kind"] != "section" {
			return nil, errors.New("wiki: orphaned published section")
		}
		pages[key] = append(pages[key], row)
	}
	return pages, nil
}

func (p *wikiPipeline) draftChanges(articles []wikiPlanPage, previous map[string][]map[string]any, old, next *compileState) (Result, error) {
	titles := map[string]string{}
	chunks := map[string]common.Chunk{}
	for _, chunk := range p.inputs.Chunks {
		chunks[chunk.ID] = chunk
	}
	for _, page := range articles {
		titles[page.key()] = page.Title
	}
	result := Result{}
	drafts := make([]wikiPageResult, len(articles))
	var jobs []common.CompilerJob
	for i, page := range articles {
		var stamps []string
		var selected []common.Chunk
		for _, id := range page.SourceChunkIDs {
			if next.Chunks[id].Stamp == "" {
				return Result{}, errors.New("wiki: unavailable evidence")
			}
			stamps = append(stamps, next.Chunks[id].Stamp)
			selected = append(selected, chunks[id])
		}
		if len(selected) == 0 {
			return Result{}, errors.New("wiki: no evidence for article")
		}
		key := page.key()
		next.Pages[key] = common.StableRowID(next.Mode, mustJSON(page), mustJSON(stamps))
		if rows := previous[key]; len(rows) > 0 && old.Pages[key] == next.Pages[key] {
			oldPage := rows[0]
			links := parseWikiStrings(oldPage["kc_outlinks"])
			if !slices.ContainsFunc(links, func(k string) bool { return titles[k] == "" }) {
				result.Retained = append(result.Retained, rows...)
				continue
			}
			// Clean dangling links in the published body, including a manual
			// edit, without letting the writer re-generate unrelated text.
			raw := firstNonEmpty(firstString(oldPage["kc_content_md_raw"]), firstString(oldPage["content_with_weight"]))
			rendered, outlinks := renderLinks(raw, p.datasetID, titles)
			drafts[i] = wikiPageResult{Slug: page.Slug, Title: page.Title, PageType: page.PageType, Topic: page.Topic, Action: "CREATE", EntityNames: page.EntityNames, RelatedKBPages: page.RelatedKB, ContentRaw: rendered, Content: rendered, Summary: firstParagraph(rendered), Outlinks: outlinks, SourceChunkIDs: page.SourceChunkIDs, SourceDocIDs: collectWikiSourceDocIDs(selected, page.SourceChunkIDs, ""), Manual: oldPage["kc_manual_edit"] == true}
			continue
		}
		writer := p.owners[selected[0].ID].pipeline(p.ctx)
		writer.docID = p.datasetID
		writer.inputs.Chunks = selected
		writer.titles = titles
		writer.plan.Pages = []wikiPlanPage{page}
		jobs = append(jobs, func() error {
			items, err := writer.runRefine()
			if err != nil {
				return err
			}
			if len(items) != 1 {
				return errors.New("wiki: writer returned no article")
			}
			drafts[i] = items[0]
			return nil
		})
	}
	if err := common.SubmitCompilerJobs(p.ctx, jobs); err != nil {
		return Result{}, err
	}
	for _, draft := range drafts {
		if draft.Slug == "" {
			continue
		}
		var templates []string
		for _, id := range draft.SourceChunkIDs {
			templates = append(templates, p.owners[id].TemplateID)
		}
		products := buildWikiPageProducts(p.tenantID, p.datasetID, []wikiPageResult{draft})
		for i := range products {
			products[i].TemplateKind = "wiki"
			products[i].Meta["compilation_template_ids"] = uniqueStrings(templates)
		}
		result.Products = append(result.Products, products...)
	}
	if err := embedProducts(p.ctx, p.deps, result.Products); err != nil {
		return Result{}, err
	}
	data, err := json.Marshal(next)
	if err != nil {
		return Result{}, err
	}
	result.State = string(data)
	return result, nil
}

func embedProducts(ctx context.Context, deps common.Deps, products []common.Product) error {
	for len(products) > 0 {
		n := min(len(products), 64)
		texts := make([]string, n)
		for i, product := range products[:n] {
			texts[i] = product.Content
		}
		vectors, err := common.Encode(ctx, deps.Embed, texts)
		if err != nil {
			return err
		}
		for i := range vectors {
			products[i].Vector = vectors[i]
		}
		products = products[n:]
	}
	return nil
}

// RunIncremental performs a side-effect-free compile outside the publishing
// transaction. Cached MAP data is never a substitute for a live source.
func RunIncremental(ctx context.Context, sources []Source, state string, published []map[string]any) (Result, error) {
	if err := ctx.Err(); err != nil {
		return Result{}, err
	}
	if len(sources) == 0 {
		return Result{State: "{}"}, nil
	}
	sources = slices.Clone(sources)
	sort.Slice(sources, func(i, j int) bool { return sources[i].Inputs.DocID < sources[j].Inputs.DocID })
	mode, err := validateSources(sources)
	if err != nil {
		return Result{}, err
	}
	p := sources[0].pipeline(ctx)
	p.docID = p.datasetID
	p.inputs.Chunks = nil
	next := newState(p.tenantID, p.datasetID, mode)
	old := &compileState{}
	if state != "" && state != "{}" {
		if err := json.Unmarshal([]byte(state), old); err != nil {
			return Result{}, fmt.Errorf("wiki: invalid publication state: %w", err)
		}
		if old.TenantID != p.tenantID || old.DatasetID != p.datasetID {
			return Result{}, errors.New("wiki: unrelated publication state")
		}
		if old.Mode != mode {
			old = &compileState{}
		}
	}
	previous, err := previousPages(next, published)
	if err != nil {
		return Result{}, err
	}
	owners, err := p.extractChanges(sources, old, next)
	if err != nil {
		return Result{}, err
	}
	p.owners = owners
	plan, err := p.articles(mode, old, next)
	if err != nil {
		return Result{}, err
	}
	if len(plan.Pages) == 0 {
		return Result{}, errors.New("wiki: no grounded articles for active sources")
	}
	result, err := p.draftChanges(plan.Pages, previous, old, next)
	if err != nil {
		return Result{}, err
	}
	if err := ctx.Err(); err != nil {
		return Result{}, err
	}
	return result, nil
}
