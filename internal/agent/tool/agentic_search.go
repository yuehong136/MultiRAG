package tool

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"

	einotool "github.com/cloudwego/eino/components/tool"
	"github.com/cloudwego/eino/schema"

	"multirag/internal/agenticrag"
)

type sourceTool struct {
	method              string
	datasets, documents []string
	top                 int
	model               string
}

func buildSourceTool(method string) Factory {
	return func(params map[string]any) (einotool.BaseTool, error) {
		for k := range params {
			switch k {
			case "kb_ids", "dataset_ids", "doc_ids", "top_k", "llm_id", "description", "function_name", "meta", "inputs", "outputs":
			default:
				return nil, fmt.Errorf("unexpected source tool option %q", k)
			}
		}
		ids, err := configuredIDs(params, "kb_ids")
		if err != nil {
			return nil, err
		}
		datasets, err := configuredIDs(params, "dataset_ids")
		if err != nil {
			return nil, err
		}
		docs, err := configuredIDs(params, "doc_ids")
		if err != nil {
			return nil, err
		}
		limit := 8
		if raw, ok := params["top_k"]; ok {
			encoded, err := json.Marshal(raw)
			if err != nil || json.Unmarshal(encoded, &limit) != nil || limit < 1 || limit > 8 || raw == nil {
				return nil, errors.New("top_k must be between 1 and 8")
			}
		}
		model, _ := params["llm_id"].(string)
		return &sourceTool{method, agenticrag.Intersect(ids, datasets), docs, limit, model}, nil
	}
}

func (t *sourceTool) Info(context.Context) (*schema.ToolInfo, error) {
	args := map[string]*schema.ParameterInfo{
		"query":    {Type: schema.String, Desc: "A specific fact to look up in the authorized sources.", Required: true},
		"keywords": {Type: schema.String, Desc: "Optional names or exact terms, separated by commas."},
	}
	if t.method == agenticrag.Tree {
		delete(args, "query")
		args["topic"] = &schema.ParameterInfo{Type: schema.String, Desc: "Topic of the requested documents.", Required: true}
	}
	return &schema.ToolInfo{Name: t.method, Desc: "Find original passages and their source identifiers using " + t.method + ".", ParamsOneOf: schema.NewParamsOneOfByParams(args)}, nil
}

type sourceMask []string

func (mask *sourceMask) UnmarshalJSON(data []byte) error {
	var ids []string
	if err := json.Unmarshal(data, &ids); err != nil || ids == nil {
		return errors.New("invalid scope")
	}
	*mask = ids
	return nil
}

type sourceQuery struct {
	Query     string     `json:"query"`
	Topic     string     `json:"topic"`
	Keywords  string     `json:"keywords"`
	Datasets  sourceMask `json:"dataset_ids"`
	Documents sourceMask `json:"doc_ids"`
}

func (t *sourceTool) InvokableRun(ctx context.Context, raw string, _ ...einotool.Option) (string, error) {
	reader, err := authenticatedReader(ctx)
	if err != nil {
		return "", err
	}
	var input sourceQuery
	decoder := json.NewDecoder(strings.NewReader(raw))
	decoder.DisallowUnknownFields()
	if len(raw) > 16384 || decoder.Decode(&input) != nil || decoder.Decode(&struct{}{}) != io.EOF || t.method != agenticrag.Tree && strings.TrimSpace(input.Query) == "" || t.method == agenticrag.Tree && strings.TrimSpace(input.Topic) == "" {
		return "", errors.New("invalid source search arguments")
	}
	ids, err := reader.narrow(t.datasets, "kb_ids")
	if err != nil {
		return "", err
	}
	if len(ids) == 0 {
		return "", agenticrag.ErrAccess
	}
	for _, id := range input.Datasets {
		if !slices.Contains(ids, id) {
			return "", agenticrag.ErrAccess
		}
	}
	ids = agenticrag.Intersect(ids, input.Datasets)
	mask, err := reader.narrow(t.documents, "doc_ids")
	if err != nil {
		return "", err
	}
	docs := agenticrag.Intersect(mask, input.Documents)
	if len(ids) == 0 || docs != nil && len(docs) == 0 {
		return sourceOutput(reader, nil, nil)
	}
	scopes, err := agenticrag.Authorize(ctx, reader.db, reader.actor, ids, docs)
	if err != nil {
		return "", err
	}
	if t.method == agenticrag.Tree {
		input.Query = input.Topic
	}
	query, keywords := agenticrag.SearchTerms(input.Query, input.Keywords)
	if t.method == agenticrag.Tree {
		scopes, err = t.navigate(ctx, reader, scopes, query)
		if err != nil {
			return "", err
		}
	}
	method := t.method
	if method == agenticrag.Tree {
		method = agenticrag.Hybrid
	}
	weight := map[string]float64{agenticrag.Hybrid: 0.7, agenticrag.Dense: 0, agenticrag.Sparse: 1}[method]
	var chunks []RetrievalChunk
	for _, scope := range scopes {
		if len(chunks) >= t.top {
			break
		}
		if scope.Documents != nil && len(scope.Documents) == 0 {
			continue
		}
		req := RetrievalRequest{Query: query, TenantID: reader.tenant, DatasetIDs: []string{scope.KB.ID}, DocScope: scope.Documents, Method: method, TopN: t.top - len(chunks), KeywordsSimilarityWeight: &weight}
		found, err := GetRetrievalService().Search(ctx, reader.db, req)
		if err != nil {
			return "", err
		}
		for _, c := range found {
			if c.DatasetID != scope.KB.ID || c.DocumentID == "" || c.ID == "" || strings.TrimSpace(c.Content) == "" || scope.Documents != nil && !slices.Contains(scope.Documents, c.DocumentID) {
				return "", agenticrag.ErrAccess
			}
			chunks = append(chunks, c)
			if len(chunks) >= t.top {
				break
			}
		}
	}
	for _, scope := range scopes {
		var sources []string
		for _, chunk := range chunks {
			if chunk.DatasetID == scope.KB.ID {
				sources = append(sources, chunk.DocumentID)
			}
		}
		if err := scope.Recheck(ctx, reader.db, reader.actor, sources); err != nil {
			return "", err
		}
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	return sourceOutput(reader, chunks, keywords)
}

func sourceOutput(reader canvasReader, chunks []RetrievalChunk, keywords []string) (string, error) {
	type hit struct {
		ID       string `json:"id"`
		Dataset  string `json:"kb_id"`
		Document string `json:"doc_id"`
		Passage  string `json:"content"`
	}
	out := make([]hit, 0, len(chunks))
	for _, c := range chunks {
		out = append(out, hit{c.ID, c.DatasetID, c.DocumentID, agenticrag.Preview(c.Content, keywords)})
	}
	data, err := json.Marshal(map[string]any{"chunks": out, "total": len(out)})
	if err != nil {
		return "", err
	}
	if len(chunks) > 0 {
		reader.state.SetRetrievalReferences(referenceChunksFromRetrieval(chunks), referenceDocAggsFromRetrieval(chunks))
	}
	return string(data), nil
}
