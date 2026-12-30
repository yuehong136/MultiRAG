package service

import (
	"context"
	"errors"
	"multirag/internal/agent/tool"
	"multirag/internal/agenticrag"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity/models"
	"multirag/internal/service/nlp"
	"strings"
	"sync"
)

// NewCanvasRetrieval keeps ordinary retrieval intact and binds each agentic
// search to the dataset owner's actual embedding registration.
func NewCanvasRetrieval(store engine.DocEngine) tool.RetrievalService {
	return tool.NewNLPRetrievalAdapterFromDeps(store).WithEmbeddingResolver(IngestionEmbeddingModel)
}

func planningComplete(model *models.ChatModel) agenticrag.Complete {
	return func(ctx context.Context, system, input string) (string, error) {
		if model == nil || model.ModelName == nil || model.ModelDriver == nil || model.APIConfig == nil {
			return "", errors.New("research model unavailable")
		}
		current := *model
		api := *model.APIConfig
		api.Context = ctx
		current.APIConfig = &api
		current.ToolConfig = nil
		resp, err := current.ChatWithMessages(ctx, []models.Message{{Role: "system", Content: system}, {Role: "user", Content: input}}, map[string]any{"temperature": 0.1, "max_tokens": 1200, "thinking": false}, nil)
		if err != nil {
			return "", err
		}
		if resp == nil || resp.Answer == nil {
			return "", ErrNoVisibleAnswer
		}
		return *resp.Answer, ctx.Err()
	}
}

// The planner needs recent conversation text, never the application prompt,
// attachment blocks, tool results, hidden reasoning or the current question twice.
func researchHistory(history []models.Message) []string {
	var out []string
	for _, msg := range history[:max(0, len(history)-1)] {
		if msg.Role != "user" && msg.Role != "assistant" {
			continue
		}
		content, ok := msg.Content.(string)
		if !ok {
			continue
		}
		var parser ThinkStreamState
		text, _ := parser.Feed(content)
		if strings.TrimSpace(text) == "" {
			continue
		}
		words := []rune(text)
		out = append(out, msg.Role+": "+string(words[:min(1200, len(words))]))
	}
	return out[max(len(out)-6, 0):]
}

func researchWeb(endpoint, key string) func(context.Context, string) ([]agenticrag.Passage, error) {
	return func(ctx context.Context, question string) ([]agenticrag.Passage, error) {
		info, err := tavilyRetrieve(ctx, endpoint, key, question)
		if err != nil {
			return nil, err
		}
		var out []agenticrag.Passage
		for _, row := range chunksFromKBInfos(info) {
			if answerString(row, "url") == "" {
				continue
			}
			out = append(out, agenticrag.Passage{ID: answerString(row, "chunk_id"), Document: answerString(row, "doc_id"), Text: answerString(row, "content_with_weight"), Data: row})
		}
		return out, ctx.Err()
	}
}

func (s *ChatPipelineService) agenticSearch(ctx context.Context, actor string, req *RetrievalTestRequest, research agenticrag.Request) (*RetrievalTestResponse, agenticrag.Status, func(context.Context) error, error) {
	var scopes []agenticrag.Scope
	var err error
	if len(req.DatasetIDs) > 0 {
		scopes, err = agenticrag.Authorize(ctx, dao.DB, actor, req.DatasetIDs, req.DocIDs)
		if err != nil {
			return nil, "", nil, err
		}
	}
	var once sync.Once
	var embedding *models.EmbeddingModel
	research.Lookup = func(ctx context.Context, claim agenticrag.Claim) ([]agenticrag.Passage, error) {
		query, terms := agenticrag.SearchTerms(claim.Query, claim.Keywords)
		selected := scopes
		// Metadata rules may narrow document access dynamically. Resolve those in
		// the existing RetrievalTest path before exposing any candidate to a model.
		if len(selected) > 0 && len(req.Filter) == 0 && claim.Method == agenticrag.Tree {
			routed, err := agenticrag.RouteDocuments(ctx, dao.DB, actor, scopes, query, 8, research.Complete)
			if err != nil {
				return nil, err
			}
			selected = routed
		}
		var out []agenticrag.Passage
		for _, scope := range selected {
			if scope.Documents != nil && len(scope.Documents) == 0 {
				continue
			}
			if err := scope.Recheck(ctx, dao.DB, actor, scope.Documents); err != nil {
				return nil, err
			}
			if len(req.Filter) == 0 && claim.Method == agenticrag.Wiki {
				passages, err := s.researchWiki(ctx, actor, scope, query, terms, min(8, *req.Size))
				if err != nil {
					return nil, err
				}
				out = append(out, passages...)
				continue
			}
			if len(req.Filter) == 0 && (claim.Method == agenticrag.Ontology || claim.Method == agenticrag.Mindmap) {
				passages, err := agenticrag.Navigate(ctx, dao.DB, s.chunks.docEngine, actor, scope, claim.Method, query, min(8, *req.Size), research.Complete)
				if err != nil {
					return nil, err
				}
				out = append(out, passages...)
				continue
			}
			request := *req
			request.Question = query
			request.DatasetIDs = []string{scope.KB.ID}
			request.DocIDs = scope.Documents
			request.sourceMode = nlp.SourceHybrid
			request.UseKG = nil
			size := min(8, *req.Size)
			request.Size = &size
			switch claim.Method {
			case agenticrag.Dense:
				weight := 1.0
				request.VectorSimilarityWeight = &weight
				request.sourceMode = nlp.SourceDense
			case agenticrag.Sparse:
				weight := 0.0
				request.VectorSimilarityWeight = &weight
				request.sourceMode = nlp.SourceSparse
			}
			res, err := s.chunks.RetrievalTest(ctx, &request, actor)
			if err != nil {
				return nil, err
			}
			if res == nil {
				return nil, errors.New("research produced no response")
			}
			if res.embedding != nil {
				once.Do(func() { embedding = res.embedding })
			}
			var docs []string
			for _, row := range res.Chunks {
				doc := answerString(row, "doc_id", "document_id")
				if doc == "" || referenceKBID(row["kb_id"]) != scope.KB.ID {
					return nil, agenticrag.ErrAccess
				}
				docs = append(docs, doc)
				out = append(out, agenticrag.Passage{Tenant: scope.KB.TenantID, Dataset: scope.KB.ID, Document: doc, ID: answerString(row, "chunk_id", "id", "_id"), Text: agenticrag.Preview(answerString(row, "content_with_weight", "content"), terms), Data: row})
			}
			if err := scope.Recheck(ctx, dao.DB, actor, docs); err != nil {
				return nil, err
			}
		}
		return out, ctx.Err()
	}
	report, err := agenticrag.Research(ctx, research)
	if err != nil {
		return nil, "", nil, err
	}
	result := &RetrievalTestResponse{embedding: embedding}
	sources := map[string][]string{}
	revisions := map[string]int64{}
	if report.Status != agenticrag.Insufficient {
		for _, row := range report.Passages {
			if row.Revision > 0 {
				if previous := revisions[row.Dataset]; previous > 0 && previous != row.Revision {
					return nil, "", nil, agenticrag.ErrAccess
				}
				revisions[row.Dataset] = row.Revision
			}
			if row.Dataset != "" {
				sources[row.Dataset] = append(sources[row.Dataset], row.Document)
			}
			result.Chunks = append(result.Chunks, row.Data)
		}
	}
	result.Total = int64(len(result.Chunks))
	recheck := func(ctx context.Context) error {
		for _, scope := range scopes {
			if revision := revisions[scope.KB.ID]; revision > 0 {
				if err := agenticrag.CheckPublication(ctx, dao.DB, scope, revision); err != nil {
					return err
				}
			}
			if err := scope.Recheck(ctx, dao.DB, actor, sources[scope.KB.ID]); err != nil {
				return err
			}
		}
		return ctx.Err()
	}
	return result, report.Status, recheck, recheck(ctx)
}
