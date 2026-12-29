package handler

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/service"
)

type chunkRetriever interface {
	RetrievalTest(context.Context, *service.RetrievalTestRequest, string) (*service.RetrievalTestResponse, error)
}

// SearchbotRetrievalTestRequest keeps kb_id separate from the array-only
// datasets/search contract. Numeric model IDs and metadata numbers stay exact.
type SearchbotRetrievalTestRequest struct {
	KBIDs                  common.StringSlice      `json:"kb_id"`
	Question               string                  `json:"question"`
	Page                   *int                    `json:"page,omitempty"`
	Size                   *int                    `json:"size,omitempty"`
	DocIDs                 []string                `json:"doc_ids,omitempty"`
	UseKG                  *bool                   `json:"use_kg,omitempty"`
	TopK                   *int                    `json:"top_k,omitempty"`
	CrossLanguages         []string                `json:"cross_languages,omitempty"`
	SearchID               *string                 `json:"search_id,omitempty"`
	Filter                 map[string]interface{}  `json:"meta_data_filter,omitempty"`
	TenantRerankID         *service.ModelReference `json:"tenant_rerank_id,omitempty"`
	RerankID               *string                 `json:"rerank_id,omitempty"`
	Keyword                *bool                   `json:"keyword,omitempty"`
	SimilarityThreshold    *float64                `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight *float64                `json:"vector_similarity_weight,omitempty"`
	Highlight              *bool                   `json:"highlight,omitempty"`
}

func (r *SearchbotRetrievalTestRequest) UnmarshalJSON(raw []byte) error {
	type requestJSON SearchbotRetrievalTestRequest
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	decoder.DisallowUnknownFields()
	return decoder.Decode((*requestJSON)(r))
}

// SearchbotHandler serves retrieval and related questions for authenticated users.
type SearchbotHandler struct {
	llm       chatLLM
	searchSvc *service.SearchService
	service   relatedQuestionsService
	retriever chunkRetriever
	asker     askService
}

type askService interface {
	Stream(context.Context, string, *service.AskRequest, func(service.AnswerFrame) error) error
}

// NewSearchbotHandlerWithAsk uses one authorized retrieval/model stack for all
// searchbot consumers. Share detail authenticates a separate beta credential.
func NewSearchbotHandlerWithAsk(svc relatedQuestionsService, retriever chunkRetriever, asker askService) *SearchbotHandler {
	h := NewSearchbotHandler(svc, retriever)
	h.asker = asker
	return h
}

func NewSearchbotHandler(svc relatedQuestionsService, retrievers ...chunkRetriever) *SearchbotHandler {
	h := &SearchbotHandler{searchSvc: service.NewSearchService(), service: svc}
	h.llm, _ = svc.(chatLLM)
	if len(retrievers) > 0 {
		h.retriever = retrievers[0]
	}
	return h
}

func (h *SearchbotHandler) Handle(c *gin.Context) {
	runRecommendation(c, h.service)
}

// RetrievalTest handles POST /api/v1/searchbots/retrieval through the same
// authorized service as datasets/search. Authentication is supplied by Router.
func (h *SearchbotHandler) RetrievalTest(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	if user == nil || strings.TrimSpace(user.ID) == "" {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "User not found")
		return
	}
	var req SearchbotRetrievalTestRequest
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"page": true, "size": true, "doc_ids": true, "cross_languages": true, "search_id": true, "meta_data_filter": true, "tenant_rerank_id": true, "rerank_id": true}); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid retrieval request")
		return
	}
	if err := common.ValidatePagination(req.Page, nil, req.Size); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	invalid := len(req.KBIDs) == 0
	for _, id := range req.KBIDs {
		if strings.TrimSpace(id) == "" || id != strings.TrimSpace(id) {
			invalid = true
		}
	}
	if req.SearchID != nil && *req.SearchID != strings.TrimSpace(*req.SearchID) {
		invalid = true
	}
	for _, id := range req.DocIDs {
		if strings.TrimSpace(id) == "" || id != strings.TrimSpace(id) {
			invalid = true
		}
	}
	mapped := &service.RetrievalTestRequest{
		DatasetIDs: []string(req.KBIDs), Question: req.Question, Page: req.Page, Size: req.Size,
		DocIDs: req.DocIDs, UseKG: req.UseKG, TopK: req.TopK, CrossLanguages: req.CrossLanguages,
		SearchID: req.SearchID, Filter: req.Filter, TenantRerankID: req.TenantRerankID,
		RerankID: req.RerankID, Keyword: req.Keyword, SimilarityThreshold: req.SimilarityThreshold,
		VectorSimilarityWeight: req.VectorSimilarityWeight, Highlight: req.Highlight,
	}
	if invalid || service.ValidateDatasetSearchRequest(mapped) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid retrieval request")
		return
	}
	// Defaults apply only when absent; saved settings may subsequently override
	// them, including explicit zero/false/[] controls.
	if mapped.Page == nil {
		value := common.DefaultPage
		mapped.Page = &value
	}
	if mapped.Size == nil {
		value := common.DefaultPageSize
		mapped.Size = &value
	}
	if mapped.TopK == nil {
		value := 1024
		mapped.TopK = &value
	}
	if mapped.UseKG == nil {
		value := false
		mapped.UseKG = &value
	}
	if mapped.Keyword == nil {
		value := false
		mapped.Keyword = &value
	}
	if mapped.SimilarityThreshold == nil {
		value := 0.0
		mapped.SimilarityThreshold = &value
	}
	if mapped.VectorSimilarityWeight == nil {
		value := 0.3
		mapped.VectorSimilarityWeight = &value
	}
	if h.retriever == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, common.CodeOperatingError, nil, "Retrieval is unavailable")
		return
	}
	result, err := h.retriever.RetrievalTest(c.Request.Context(), mapped, user.ID)
	switch {
	case errors.Is(err, service.ErrRetrievalArgument), errors.Is(err, service.ErrSearchbotArgument):
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid retrieval request")
	case errors.Is(err, service.ErrDatasetAccessDenied), errors.Is(err, service.ErrSearchbotAccessDenied):
		common.ResponseWithCodeData(c, common.CodeForbidden, nil, "No authorization for the selected resources")
	case err != nil || result == nil:
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Retrieval failed")
	default:
		common.SuccessWithData(c, result, "success")
	}
}

// Ask streams cumulative visible answers and their actual citations. The first
// write is delayed until preparation succeeds, preserving normal auth errors.
func (h *SearchbotHandler) Ask(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	if user == nil || !validActor(user.ID) {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "User not found")
		return
	}
	var req service.AskRequest
	if err := bindObjectJSON(c, &req); err != nil || service.ValidateAskRequest(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid ask request")
		return
	}
	if h.asker == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, common.CodeOperatingError, nil, "Ask is unavailable")
		return
	}
	streamAsk(c, h.asker, user.ID, &req)
}

func streamAsk(c *gin.Context, asker askService, actor string, req *service.AskRequest) {
	disableWriteDeadlineForSSE(c)
	ctx := c.Request.Context()
	write := func(value any, code common.ErrorCode, message string) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		raw, err := json.Marshal(gin.H{"code": code, "message": message, "data": value})
		if err != nil {
			return err
		}
		c.Header("Content-Type", "text/event-stream")
		c.Header("Cache-Control", "no-cache")
		c.Header("X-Accel-Buffering", "no")
		if _, err := io.WriteString(c.Writer, "data: "+string(raw)+"\n\n"); err != nil {
			return err
		}
		c.Writer.Flush()
		return ctx.Err()
	}
	err := asker.Stream(ctx, actor, req, func(frame service.AnswerFrame) error {
		return write(frame, common.CodeSuccess, "")
	})
	if err != nil {
		if ctx.Err() != nil {
			return
		}
		if !c.Writer.Written() {
			switch {
			case errors.Is(err, service.ErrSearchbotAccessDenied), errors.Is(err, service.ErrDatasetAccessDenied):
				common.ResponseWithCodeData(c, common.CodeForbidden, nil, "No authorization for the selected resources")
			case errors.Is(err, service.ErrSearchbotArgument), errors.Is(err, service.ErrRetrievalArgument):
				common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid ask request")
			default:
				common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Ask failed")
			}
		} else {
			_ = write(service.AnswerFrame{Reference: map[string]interface{}{"chunks": []any{}, "doc_aggs": []any{}}}, common.CodeServerError, "Ask failed")
		}
		return
	}
	_ = write(true, common.CodeSuccess, "")
}

func validActor(id string) bool { return strings.TrimSpace(id) != "" && id == strings.TrimSpace(id) }

// SearchbotDetail serves only a public preview. No model or retrieval work runs here.
func (h *SearchbotHandler) SearchbotDetail(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	ids := c.QueryArray("search_id")
	if len(ids) != 1 || strings.TrimSpace(ids[0]) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "search_id is required")
		return
	}
	headers := c.Request.Header.Values("Authorization")
	if len(headers) != 1 {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "Authentication error: API key is invalid!")
		return
	}
	user, code, err := service.NewUserService().GetUserByBetaAPIToken(c.Request.Context(), headers[0], ids[0])
	if err != nil {
		if code == common.CodeServerError {
			jsonInternalError(c, err)
			return
		}
		common.ResponseWithCodeData(c, code, nil, "Authentication error: API key is invalid!")
		return
	}
	detail, err := h.searchSvc.GetSearchShareDetail(c.Request.Context(), user.ID, ids[0])
	if err != nil {
		switch err.Error() {
		case "has no permission for this operation":
			common.ResponseWithCodeData(c, common.CodeOperatingError, nil, "Has no permission for this operation.")
		case "can't find this Search App":
			common.ResponseWithCodeData(c, common.CodeDataError, nil, "Can't find this Search App!")
		default:
			jsonInternalError(c, err)
		}
		return
	}
	if strings.HasPrefix(strings.Fields(headers[0])[1], "sbd_") && (detail.TenantID != user.ID || detail.CreatedBy != user.ID) {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "Authentication error: API key is invalid!")
		return
	}
	common.SuccessWithData(c, detail, "success")
}

func (h *SearchbotHandler) MindMap(c *gin.Context) {
	runMindMap(c, h.searchSvc, h.retriever, h.llm, false)
}
