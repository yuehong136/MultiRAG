//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package dataset

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"math/rand"
	"multirag/internal/dao"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity/models"
	coresvc "multirag/internal/service"
)

const defaultEmbeddingCheckNum = 5

type embeddingCheckSample struct {
	ChunkID           string
	DocID             string
	DocName           string
	VectorField       string
	Vector            []float64
	ContentWithWeight string
	QuestionKeywords  []string
}

// CheckEmbedding checks whether a new embedding model is compatible with stored vectors.
func (s *DatasetService) CheckEmbedding(ctx context.Context, userID, datasetID string, req *coresvc.CheckEmbeddingRequest, store engine.DocEngine) (*coresvc.EmbeddingCheckResponse, common.ErrorCode, error) {
	datasetID, err := coresvc.NormalizeDatasetID(strings.TrimSpace(datasetID))
	if err != nil {
		return nil, common.CodeDataError, err
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("database operation failed")
	}
	if req == nil || strings.TrimSpace(req.EmbeddingID) == "" {
		return nil, common.CodeDataError, errors.New("`embd_id` is required.")
	}
	embeddingID := strings.TrimSpace(req.EmbeddingID)
	checkNum := defaultEmbeddingCheckNum
	if req.CheckNum != nil {
		checkNum = *req.CheckNum
	}
	if checkNum < 1 || checkNum > 100 {
		return nil, common.CodeDataError, errors.New("check_num must be between 1 and 100")
	}
	if store == nil {
		return nil, common.CodeServerError, errors.New("Document engine is not initialized")
	}
	embeddingModel, err := coresvc.NewModelProviderService().GetEmbeddingModel(ctx, kb.TenantID, embeddingID)
	if err != nil {
		return nil, common.CodeDataError, errors.New("Embedding model is unavailable")
	}
	samples, err := s.sampleRandomChunksWithVectors(ctx, kb.TenantID, datasetID, checkNum, store)
	if err != nil {
		if errors.Is(err, errInvalidEmbeddingSample) {
			return nil, common.CodeDataError, err
		}
		return nil, common.CodeServerError, errors.New("Failed to sample embedded chunks")
	}

	results := make([]coresvc.EmbeddingCheckResult, 0, len(samples))
	effectiveSimilarities := make([]float64, 0, len(samples))
	matchMode := ""
	for _, sample := range samples {
		title := sample.DocName
		if strings.TrimSpace(title) == "" {
			title = "Title"
		}

		textInput := strings.Join(sample.QuestionKeywords, "\n")
		if strings.TrimSpace(textInput) == "" {
			textInput = sample.ContentWithWeight
		}
		textInput = datasetCleanEmbeddingText(textInput)
		if textInput == "" {
			results = append(results, coresvc.EmbeddingCheckResult{ChunkID: sample.ChunkID, Reason: "no_text"})
			continue
		}
		if ctx.Err() != nil {
			return nil, common.CodeServerError, errors.New("Embedding check canceled")
		}
		vectors, err := datasetEncodeEmbedding(ctx, embeddingModel, []string{title, textInput})
		if err != nil || !validDatasetVector(vectors[0]) || !validDatasetVector(vectors[1]) {
			return nil, common.CodeDataError, errors.New("Embedding failure. Invalid embedding response")
		}
		if len(vectors[1]) != len(sample.Vector) {
			return nil, common.CodeDataError, fmt.Errorf("Embedding failure. The dimension (%d) of given embedding model is different from the original (%d)", len(vectors[1]), len(sample.Vector))
		}

		simContent := datasetCosSim(vectors[1], sample.Vector)
		simMix := datasetCosSim(datasetMixVectors(vectors[0], vectors[1], 0.1), sample.Vector)
		sim, mode := simContent, "content_only"
		if simMix > sim {
			sim, mode = simMix, "title+content"
		}
		if matchMode == "" {
			matchMode = mode
		} else if mode != matchMode {
			matchMode = "mixed"
		}
		effectiveSimilarities = append(effectiveSimilarities, sim)
		results = append(results, coresvc.EmbeddingCheckResult{
			ChunkID:     sample.ChunkID,
			DocID:       sample.DocID,
			DocName:     sample.DocName,
			VectorField: sample.VectorField,
			VectorDim:   len(sample.Vector),
			CosSim:      datasetRoundFloat(sim, 6),
		})
	}

	summary := datasetEmbeddingCheckSummary(datasetID, embeddingID, len(samples), effectiveSimilarities, matchMode)
	average := summary.AvgCosSim
	summary.AvgCosSim = datasetRoundFloat(average, 6)
	response := &coresvc.EmbeddingCheckResponse{Summary: summary, Results: results}
	if len(effectiveSimilarities) == 0 {
		return nil, common.CodeDataError, errors.New("No embedded chunks are available to compare.")
	}
	if average >= 0.9 {
		return response, common.CodeSuccess, nil
	}
	return response, common.CodeNotEffective, errors.New("Embedding model switch failed: the average similarity between old and new vectors is below 0.9, indicating incompatible vector spaces.")
}

func (s *DatasetService) sampleRandomChunksWithVectors(ctx context.Context, tenantID, datasetID string, n int, store engine.DocEngine) ([]embeddingCheckSample, error) {
	if n < 0 {
		return nil, errors.New("invalid embedding sample size")
	}
	if n == 0 {
		return nil, nil
	}
	indexName := "multirag_" + tenantID
	search := func(offset int) (*types.SearchResult, error) {
		return store.Search(ctx, &types.SearchRequest{
			IndexNames: []string{indexName}, KbIDs: []string{datasetID}, Offset: offset, Limit: 1,
			SelectFields: []string{"id", "kb_id"},
			Filter:       map[string]any{"kb_id": datasetID, "available_int": 1},
		})
	}
	first, err := search(0)
	if err != nil {
		return nil, err
	}
	if first == nil || first.Total <= 0 {
		return nil, nil
	}
	limit := int(min(first.Total, 1000))
	offsets := rand.Perm(limit)[:min(n, limit)]
	sort.Ints(offsets)
	samples := make([]embeddingCheckSample, 0, len(offsets))
	seen := make(map[string]bool, len(offsets))
	for _, offset := range offsets {
		result := first
		if offset != 0 {
			result, err = search(offset)
			if err != nil {
				return nil, err
			}
		}
		if result == nil || len(result.Chunks) != 1 {
			return nil, errInvalidEmbeddingSample
		}
		row := result.Chunks[0]
		chunkID := datasetChunkID(row)
		scope, _ := coresvc.TagScopeString(row["kb_id"])
		if chunkID == "" || seen[chunkID] || scope != datasetID {
			return nil, errInvalidEmbeddingSample
		}
		seen[chunkID] = true
		fullChunk, err := store.GetChunk(ctx, indexName, chunkID, []string{datasetID})
		if err != nil {
			return nil, err
		}
		chunkMap, _ := fullChunk.(map[string]any)
		scope, _ = coresvc.TagScopeString(chunkMap["kb_id"])
		if scope != datasetID || datasetChunkID(chunkMap) != chunkID {
			return nil, errInvalidEmbeddingSample
		}
		vectorField := datasetGuessVecField(chunkMap)
		if vectorField == "" {
			return nil, errInvalidEmbeddingSample
		}
		vector := datasetAsFloatVec(chunkMap[vectorField])
		if fmt.Sprintf("q_%d_vec", len(vector)) != vectorField || !validDatasetVector(vector) {
			return nil, errInvalidEmbeddingSample
		}
		samples = append(samples, embeddingCheckSample{
			ChunkID:           chunkID,
			DocID:             datasetString(chunkMap["doc_id"]),
			DocName:           datasetString(chunkMap["docnm_kwd"]),
			VectorField:       vectorField,
			Vector:            vector,
			ContentWithWeight: datasetString(chunkMap["content_with_weight"]),
			QuestionKeywords:  datasetStringSlice(chunkMap["question_kwd"]),
		})
	}
	return samples, nil
}

var errInvalidEmbeddingSample = errors.New("Invalid sampled chunk scope or embedding vector")

var datasetVectorField = regexp.MustCompile("^q_[0-9]+_vec$")

func datasetGuessVecField(src map[string]any) string {
	field := ""
	for k := range src {
		if datasetVectorField.MatchString(k) {
			if field != "" {
				return ""
			}
			field = k
		}
	}
	return field
}

func datasetAsFloatVec(v interface{}) []float64 {
	switch val := v.(type) {
	case string:
		parts := strings.Split(val, "\t")
		result := make([]float64, len(parts))
		for i, part := range parts {
			f, err := strconv.ParseFloat(part, 64)
			if err != nil {
				return nil
			}
			result[i] = f
		}
		return result
	case []float64:
		return val
	case []float32:
		res := make([]float64, len(val))
		for i, x := range val {
			res[i] = float64(x)
		}
		return res
	case []int:
		res := make([]float64, len(val))
		for i, x := range val {
			res[i] = float64(x)
		}
		return res
	case []any:
		res := make([]float64, len(val))
		for i, item := range val {
			switch v := item.(type) {
			case float64:
				res[i] = v
			case float32:
				res[i] = float64(v)
			case int:
				res[i] = float64(v)
			case string, json.Number:
				f, err := strconv.ParseFloat(fmt.Sprint(v), 64)
				if err != nil {
					return nil
				}
				res[i] = f
			default:
				return nil
			}
		}
		return res
	}
	return nil
}

func datasetVectorNorm(vector []float64) float64 {
	var sum float64
	for _, v := range vector {
		sum += v * v
	}
	return math.Sqrt(sum)
}

func validDatasetVector(vector []float64) bool {
	norm := datasetVectorNorm(vector)
	return norm > 1e-12 && !math.IsInf(norm, 0)
}

func datasetCosSim(a, b []float64) float64 {
	na, nb := datasetVectorNorm(a), datasetVectorNorm(b)
	if len(a) != len(b) || na <= 1e-12 || nb <= 1e-12 {
		return 0
	}
	var sim float64
	for i := range a {
		sim += (a[i] / na) * (b[i] / nb)
	}
	return max(-1, min(sim, 1))
}

var datasetTableTags = regexp.MustCompile("</?(table|td|caption|tr|th)( [^<>]{0,12})?>")

func datasetCleanEmbeddingText(s string) string {
	return strings.TrimSpace(datasetTableTags.ReplaceAllString(s, " "))
}

func datasetEncodeEmbedding(ctx context.Context, embeddingModel *models.EmbeddingModel, texts []string) ([][]float64, error) {
	data, err := embeddingModel.Embed(ctx, texts)
	if err != nil {
		return nil, err
	}
	return models.EmbeddingVectors(data, len(texts))
}

func datasetMixVectors(titleVector, contentVector []float64, titleWeight float64) []float64 {
	if len(titleVector) != len(contentVector) {
		return contentVector
	}
	mixed := make([]float64, len(contentVector))
	contentWeight := 1 - titleWeight
	for i := range contentVector {
		mixed[i] = titleWeight*titleVector[i] + contentWeight*contentVector[i]
	}
	return mixed
}

func datasetEmbeddingCheckSummary(datasetID, embeddingID string, sampled int, similarities []float64, matchMode string) coresvc.EmbeddingCheckSummary {
	summary := coresvc.EmbeddingCheckSummary{
		KBID:      datasetID,
		Model:     embeddingID,
		Sampled:   sampled,
		Valid:     len(similarities),
		MatchMode: matchMode,
	}
	if len(similarities) == 0 {
		return summary
	}
	minValue := similarities[0]
	maxValue := similarities[0]
	total := 0.0
	for _, value := range similarities {
		total += value
		if value < minValue {
			minValue = value
		}
		if value > maxValue {
			maxValue = value
		}
	}
	summary.AvgCosSim = total / float64(len(similarities))
	summary.MinCosSim = datasetRoundFloat(minValue, 6)
	summary.MaxCosSim = datasetRoundFloat(maxValue, 6)
	return summary
}

func datasetRoundFloat(value float64, places int) float64 {
	factor := math.Pow10(places)
	return math.Round(value*factor) / factor
}

func datasetChunkID(chunk map[string]interface{}) string {
	for _, key := range []string{"id", "_id"} {
		if value, _ := coresvc.TagScopeString(chunk[key]); value != "" {
			return value
		}
	}
	return ""
}

func datasetString(value interface{}) string {
	switch typedValue := value.(type) {
	case string:
		return typedValue
	case fmt.Stringer:
		return typedValue.String()
	case nil:
		return ""
	default:
		return fmt.Sprint(typedValue)
	}
}

func datasetStringSlice(value interface{}) []string {
	switch typedValue := value.(type) {
	case []string:
		return typedValue
	case []interface{}:
		values := make([]string, 0, len(typedValue))
		for _, item := range typedValue {
			if s := strings.TrimSpace(datasetString(item)); s != "" {
				values = append(values, s)
			}
		}
		return values
	case string:
		if typedValue == "" {
			return nil
		}
		return []string{typedValue}
	default:
		return nil
	}
}
