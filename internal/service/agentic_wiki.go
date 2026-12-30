package service

import (
	"cmp"
	"context"
	"errors"
	"slices"
	"strings"

	"multirag/internal/agenticrag"
	"multirag/internal/dao"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	knowledgecompile "multirag/internal/ingestion/knowledge_compile"
)

const wikiSearchLimit = 12

// Use only the committed compiler manifest. Physical index rows can contain
// drafts or a replacement publication that has yet to commit.
func (s *ChatPipelineService) researchWiki(ctx context.Context, actor string, scope agenticrag.Scope, query string, terms []string, limit int) ([]agenticrag.Passage, error) {
	kb := scope.KB
	pub, err := knowledgecompile.ReadPublication(ctx, dao.DB, kb.TenantID, kb.ID)
	if err != nil || pub.Busy || pub.Applied < 1 {
		return nil, err
	}
	view := DatasetArtifacts{db: dao.DB, kb: *kb}
	refs, err := wikiReferences(ctx, scope, pub.Rows, query, view.pageEmbedding)
	if err != nil {
		return nil, err
	}
	passages, err := agenticrag.ReadPublishedSources(ctx, dao.DB, s.chunks.docEngine, actor, scope, pub.Applied, refs, limit)
	if err != nil {
		return nil, err
	}
	for i := range passages {
		passages[i].Text = agenticrag.Preview(passages[i].Text, terms)
	}
	return passages, nil
}

// Fuse independently ranked BM25 and cosine results. Authoritative source IDs
// stay separate from page text, including when the query has no lexical hit.
func wikiReferences(ctx context.Context, scope agenticrag.Scope, rows []map[string]any, query string, embed func(context.Context, string) ([]float32, error)) ([]agenticrag.SourceReference, error) {
	var pages []artifactPage
	refs := map[string]agenticrag.SourceReference{}
	store := kc.NewMemStore()
	dim := 0
	for _, row := range rows {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		kind, slug := knowledgecompile.WikiIdentity(row)
		if kind == "" || slug == "" {
			continue
		}
		documents, chunks := artifactStrings(row["source_doc_ids"]), artifactStrings(row["source_chunk_ids"])
		if len(documents) == 0 || len(chunks) == 0 || len(agenticrag.Intersect(scope.Documents, documents)) != len(documents) {
			continue
		}
		id := artifactText(row, "id")
		refs[id] = agenticrag.SourceReference{Documents: documents, Chunks: chunks}
		pages = append(pages, artifactPage{
			id: id, kind: kind, slug: slug, title: artifactText(row, "kc_title"), row: row,
			summary: artifactText(row, "kc_summary") + " " + artifactText(row, "content_with_weight"),
		})
		vector, err := kc.VectorFromChunkMap(row, dim)
		if err != nil {
			return nil, err
		}
		if len(vector) > 0 {
			dim = len(vector)
			store.Add(kc.Product{ID: id, Vector: vector})
		}
	}
	scores := map[string]float64{}
	var order []string
	add := func(id string, rank int) {
		if _, ok := scores[id]; !ok {
			order = append(order, id)
		}
		scores[id] += 1 / float64(60+rank)
	}
	query = strings.TrimSpace(query)
	if query == "" {
		return nil, nil
	}
	lexical := rankWikiPages(pages, strings.ToLower(query))
	for i, page := range lexical[:min(len(lexical), wikiSearchLimit)] {
		add(page.id, i+1)
	}
	if dim > 0 && (scope.KB.TenantEmbdID != nil || scope.KB.EmbdID != "") {
		vector, err := embed(ctx, query)
		if err != nil {
			return nil, err
		}
		if len(vector) != dim {
			return nil, errors.New("incompatible wiki embedding dimension")
		}
		for i, hit := range store.TopK(vector, wikiSearchLimit, -1) {
			add(hit.ID, i+1)
		}
	}
	slices.SortStableFunc(order, func(a, b string) int { return cmp.Compare(scores[b], scores[a]) })
	out := make([]agenticrag.SourceReference, 0, min(wikiSearchLimit, len(order)))
	for _, id := range order[:min(len(order), wikiSearchLimit)] {
		out = append(out, refs[id])
	}
	return out, ctx.Err()
}
