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

package task

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/agent/runtime"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	componentpkg "multirag/internal/ingestion/component"
	pipelinepkg "multirag/internal/ingestion/pipeline"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

type ProgressFunc func(prog float64, msg string)

type docService interface {
	GetDocumentMetadataByID(docID string) (map[string]any, error)
	SetDocumentMetadata(docID string, meta map[string]any) error
}

type chunkCounter interface {
	IncrementChunkNum(docID, kbID string, chunkNum, tokenConsumption int, duration float64) error
}

type defaultDocService struct {
	ctx    context.Context
	userID string
}
type defaultChunkCounter struct {
	tx  *gorm.DB
	doc *entity.Document
}

func (d *defaultDocService) GetDocumentMetadataByID(id string) (map[string]any, error) {
	return service.NewDocumentService().GetDocumentMetadataByID(d.ctx, id, d.userID)
}
func (d *defaultDocService) SetDocumentMetadata(id string, meta map[string]any) error {
	return service.NewDocumentService().SetDocumentMetadata(d.ctx, id, d.userID, meta)
}
func (d *defaultChunkCounter) IncrementChunkNum(docID, kbID string, chunkNum, tokenConsumption int, duration float64) error {
	if d.tx == nil || d.doc == nil || d.doc.ID != docID || d.doc.KbID != kbID {
		return fmt.Errorf("missing ingestion transaction")
	}
	return service.NewDocumentService().ApplyDocumentCounts(d.tx, d.doc, int64(chunkNum), int64(tokenConsumption), duration)
}

func encodeTexts(model *models.EmbeddingModel, texts []string) ([][]float64, int, error) {
	if model == nil || model.ModelDriver == nil {
		return nil, 0, fmt.Errorf("embedding model unavailable")
	}
	if model.MaxTokens > 0 {
		texts = TruncateTexts(texts, model.MaxTokens)
	}
	embeds, err := model.Embed(texts)
	if err != nil {
		return nil, 0, err
	}
	vecs := make([][]float64, len(embeds))
	totalTokens := 0
	for i, v := range embeds {
		vecs[i] = v.Embedding
		count := v.TokenCount
		if count == 0 {
			count = tokenizer.NumTokensFromString(texts[i])
		}
		if count > math.MaxInt-totalTokens {
			return nil, 0, errors.New("embedding token count overflow")
		}
		totalTokens += count
	}
	return vecs, totalTokens, nil
}

type PipelineExecutor struct {
	pipelineDSL        string
	taskCtx            *TaskContext
	dataflowID         string
	pipelineTitle      *string
	embeddingBatchSize int
	docBulkSize        int
	progressFunc       ProgressFunc

	docSvc                docService
	chunkCounter          chunkCounter
	insertChunksFunc      func(ctx context.Context, chunks []map[string]any, baseName string, datasetID string) ([]string, error)
	logCreateFunc         func(log *entity.PipelineOperationLog) error
	getEmbeddingModelFunc func(tenantID, embdID string) (*models.EmbeddingModel, error)
	loadDSLFunc           func(ctx context.Context, dataflowID string) (string, string, error)
	runPipelineFunc       func(ctx context.Context, dsl string) (map[string]any, string, error)
}

func validateDataflowTaskContext(taskCtx *TaskContext) error {
	if taskCtx == nil {
		return fmt.Errorf("dataflow service: nil task context")
	}
	if taskCtx.Doc.ID == "" {
		return fmt.Errorf("dataflow service: empty document id")
	}
	if taskCtx.Doc.KbID == "" {
		return fmt.Errorf("dataflow service: empty document knowledgebase id")
	}
	if taskCtx.Doc.Name == nil || *taskCtx.Doc.Name == "" {
		return fmt.Errorf("dataflow service: empty document name")
	}
	if taskCtx.KB.ID == "" || taskCtx.KB.ID != taskCtx.Doc.KbID {
		return fmt.Errorf("dataflow service: empty knowledgebase id")
	}
	if taskCtx.KB.EmbdID == "" && taskCtx.KB.TenantEmbdID == nil && taskCtx.Tenant.EmbdID == "" && taskCtx.Tenant.TenantEmbdID == nil {
		return fmt.Errorf("dataflow service: empty embedding model id")
	}
	if taskCtx.Tenant.ID == "" || taskCtx.KB.TenantID != taskCtx.Tenant.ID {
		return fmt.Errorf("dataflow service: empty tenant id")
	}
	return nil
}

func NewDataflowService(
	taskCtx *TaskContext,
	dataflowID string,
	embeddingBatchSize int,
	docBulkSize int,
) (*PipelineExecutor, error) {
	if err := validateDataflowTaskContext(taskCtx); err != nil {
		return nil, err
	}
	if taskCtx.Ctx == nil {
		taskCtx.Ctx = context.Background()
	}
	if strings.TrimSpace(dataflowID) == "" {
		return nil, fmt.Errorf("dataflow service: empty dataflow id")
	}
	progressFn := func(prog float64, msg string) {}
	if taskCtx != nil && taskCtx.ProgressFunc != nil {
		progressFn = taskCtx.ProgressFunc
	}
	userID := ""
	if taskCtx.IngestionTask != nil {
		userID = taskCtx.IngestionTask.UserID
	}
	svc := &PipelineExecutor{
		taskCtx:            taskCtx,
		dataflowID:         strings.TrimSpace(dataflowID),
		embeddingBatchSize: embeddingBatchSize,
		docBulkSize:        docBulkSize,
		progressFunc:       progressFn,
		docSvc:             &defaultDocService{ctx: taskCtx.Ctx, userID: userID},
		chunkCounter:       &defaultChunkCounter{},
		insertChunksFunc: func(ctx context.Context, chunks []map[string]any, baseName string, datasetID string) ([]string, error) {
			if engine.Get() == nil {
				return nil, fmt.Errorf("document engine unavailable")
			}
			return engine.Get().InsertChunks(ctx, chunks, baseName, datasetID)
		},
		logCreateFunc: dao.NewPipelineOperationLogDAO().Create,
		getEmbeddingModelFunc: func(tenantID, embdID string) (*models.EmbeddingModel, error) {
			return service.IngestionEmbeddingModel(taskCtx.Ctx, &taskCtx.KB)
		},
	}
	svc.loadDSLFunc = svc.defaultLoadDSL
	svc.runPipelineFunc = svc.defaultRunPipeline
	return svc, nil
}

func (s *PipelineExecutor) WithProgressFunc(fn ProgressFunc) *PipelineExecutor {
	s.progressFunc = fn
	return s
}

func (s *PipelineExecutor) WithInsertChunksFunc(f func(ctx context.Context, chunks []map[string]any, baseName string, datasetID string) ([]string, error)) *PipelineExecutor {
	s.insertChunksFunc = f
	return s
}

func (s *PipelineExecutor) WithLogCreateFunc(f func(log *entity.PipelineOperationLog) error) *PipelineExecutor {
	s.logCreateFunc = f
	return s
}

func (s *PipelineExecutor) WithGetEmbeddingModelFunc(f func(tenantID, embdID string) (*models.EmbeddingModel, error)) *PipelineExecutor {
	s.getEmbeddingModelFunc = f
	return s
}

func (s *PipelineExecutor) WithDocService(d docService) *PipelineExecutor {
	s.docSvc = d
	return s
}

func (s *PipelineExecutor) WithChunkCounter(c chunkCounter) *PipelineExecutor {
	s.chunkCounter = c
	return s
}

func (s *PipelineExecutor) WithLoadDSLFunc(f func(ctx context.Context, dataflowID string) (string, string, error)) *PipelineExecutor {
	s.loadDSLFunc = f
	return s
}

func (s *PipelineExecutor) WithRunPipelineFunc(f func(ctx context.Context, dsl string) (map[string]any, string, error)) *PipelineExecutor {
	s.runPipelineFunc = f
	return s
}

func (s *PipelineExecutor) KB() *entity.Knowledgebase { return &s.taskCtx.KB }
func (s *PipelineExecutor) Doc() *entity.Document     { return &s.taskCtx.Doc }
func (s *PipelineExecutor) Tenant() *entity.Tenant    { return &s.taskCtx.Tenant }

func (s *PipelineExecutor) Execute(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}

	dsl, correctedID, err := s.loadDSLFunc(ctx, s.dataflowID)
	if err != nil {
		return err
	}
	if correctedID != "" {
		s.dataflowID = correctedID
	}

	pipelineOutput, pipelineDSL, err := s.runPipelineFunc(ctx, dsl)
	if err != nil {
		return err
	}

	if s.taskCtx.Doc.ID == CanvasDebugDocID {
		return nil
	}
	s.pipelineDSL = pipelineDSL
	return s.processOutput(ctx, pipelineOutput)
}

// processOutput validates the terminal payload before any external write.
func (s *PipelineExecutor) processOutput(ctx context.Context, output map[string]any) error {
	start := time.Now()
	if err := ctx.Err(); err != nil {
		return err
	}
	chunks := s.normalizeChunks(output)
	if chunks == nil {
		explicitEmpty := false
		for _, key := range []string{"text", "html", "markdown"} {
			if value, ok := output[key].(string); ok && value == "" {
				explicitEmpty = true
			}
		}
		if !explicitEmpty {
			return fmt.Errorf("ingestion pipeline produced no usable output")
		}
	}
	tokenCount := GetEmbeddingTokenConsumption(output)
	if tokenCount < 0 {
		return errors.New("negative embedding token count")
	}
	images := make(chunkImages)
	dimension := 0
	var pending []map[string]any
	for i, chunk := range chunks {
		text, ok := chunk["text"].(string)
		if !ok || strings.TrimSpace(text) == "" {
			return fmt.Errorf("invalid text for chunk %d", i)
		}
		// Never accept identities or storage references selected by a canvas.
		chunk["id"] = ChunkID(text, s.Doc().ID)
		delete(chunk, "content_with_weight")
		if err := images.collect(chunk, s.KB().ID); err != nil {
			return err
		}
		found := false
		for k, v := range chunk {
			if !matchQVec.MatchString(k) {
				continue
			}
			n, _ := strconv.Atoi(k[2 : len(k)-4])
			if found || n <= 0 || dimension != 0 && n != dimension {
				return errors.New("inconsistent embedding vector dimensions")
			}
			found = true
			dimension = n
			if list, ok := v.([]any); ok {
				vector := make([]float64, len(list))
				for j, item := range list {
					number, ok := item.(float64)
					if !ok {
						return errors.New("invalid vector value")
					}
					vector[j] = number
				}
				v = vector
				chunk[k] = vector
			}
			vector, ok := v.([]float64)
			if !ok || len(vector) != n {
				return errors.New("invalid embedding vector")
			}
			for _, value := range vector {
				if math.IsNaN(value) || math.IsInf(value, 0) {
					return errors.New("non-finite vector")
				}
			}
		}
		if !found {
			pending = append(pending, chunk)
		}
	}
	if len(pending) > 0 {
		// embedChunks attaches vectors to the original maps, retaining the
		// input order and token consumption of already embedded chunks.
		encoded, total, err := s.embedChunks(ctx, pending, tokenCount)
		if err != nil {
			return err
		}
		tokenCount = total
		for key := range encoded[0] {
			if matchQVec.MatchString(key) {
				n, _ := strconv.Atoi(key[2 : len(key)-4])
				if dimension != 0 && dimension != n {
					return errors.New("inconsistent embedding vector dimensions")
				}
				dimension = n
			}
		}
	}
	metadata := s.processChunks(chunks)
	// IDs are content-addressed. Index duplicate sections once and count the
	// distinct stored rows. Keep all extraction results in merged metadata.
	seen := map[string]bool{}
	unique := chunks[:0]
	for _, ck := range chunks {
		id := ck["id"].(string)
		if !seen[id] {
			unique = append(unique, ck)
			seen[id] = true
		}
	}
	chunks = unique
	if err := ctx.Err(); err != nil {
		return err
	}
	s.progress(0.82, "[DOC Engine]:\nStart to index...")
	indexStart := time.Now()
	persist := func(total int, markIndexing func()) error {
		if err := s.incrementChunkNum(s.Doc().ID, s.KB().ID, total, tokenCount, time.Since(start).Seconds()); err != nil {
			return err
		}
		if s.pipelineDSL != "" {
			if err := s.recordPipelineLog(s.Doc().ID, s.pipelineDSL, "done"); err != nil {
				return err
			}
		}
		return images.upload(ctx, storage.GetStorageFactory().GetStorage(), s.KB().ID, chunks, func() error {
			if len(chunks) > 0 {
				markIndexing()
				if err := s.insertChunks(ctx, chunks); err != nil {
					return err
				}
			}
			if err := ctx.Err(); err != nil {
				return err
			}
			return s.updateDocumentMetadata(s.Doc().ID, metadata)
		})
	}
	if counter, ok := s.chunkCounter.(*defaultChunkCounter); ok {
		t := s.taskCtx.IngestionTask
		if t == nil || t.UserID == "" || t.ID == "" || t.DocumentID != s.Doc().ID || t.DatasetID != s.KB().ID || engine.Get() == nil {
			return errors.New("missing ingestion persistence context")
		}
		store := service.NewDocumentService()
		err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
			var doc entity.Document
			lock := clause.Locking{Strength: "UPDATE"}
			if err := tx.Clauses(lock).Where("id=? AND kb_id=? AND status=?", t.DocumentID, t.DatasetID, "1").Take(&doc).Error; err != nil {
				return err
			}
			kb, err := service.AuthorizeDocumentDelete(tx, t.DatasetID, t.UserID, true)
			if err != nil {
				return err
			}
			if kb.TenantID != s.Tenant().ID || doc.Run == nil || *doc.Run != "1" {
				return context.Canceled
			}
			var current entity.IngestionTask
			if err := tx.Clauses(lock).Where("id=? AND dataset_id=? AND document_id=? AND user_id=?", t.ID, t.DatasetID, t.DocumentID, t.UserID).Take(&current).Error; err != nil {
				return err
			}
			if current.Status != common.IngestionTaskRunning {
				return context.Canceled
			}
			counter.tx, counter.doc = tx, &doc
			s.logCreateFunc = func(log *entity.PipelineOperationLog) error { return tx.Create(log).Error }
			if err := tx.Model(&current).Update("status", common.IngestionTaskCompleted).Error; err != nil {
				return err
			}
			if err := tx.Model(&doc).Updates(map[string]any{"run": entity.TaskStatusDone, "progress": 1, "progress_msg": "Indexing done"}).Error; err != nil {
				return err
			}
			if err := tx.Create(&entity.IngestionTaskLog{TaskID: t.ID, Checkpoint: entity.JSONMap{"chunks": len(chunks), "tokens": tokenCount, "status": common.IngestionTaskCompleted}}).Error; err != nil {
				return err
			}
			return store.PersistIngestion(ctx, kb, &doc, dimension, seen, persist)
		})
		if err != nil {
			return err
		}
		t.Status = common.IngestionTaskCompleted
	} else if err := persist(len(chunks), func() {}); err != nil {
		return err
	}
	s.progress(1, fmt.Sprintf("Indexing done (%.2fs). Task done (%.2fs)", time.Since(indexStart).Seconds(), time.Since(start).Seconds()))
	return nil
}

func (s *PipelineExecutor) normalizeChunks(output map[string]any) []map[string]any {
	return NormalizeChunks(output)
}

func (s *PipelineExecutor) embedChunks(ctx context.Context, chunks []map[string]any, tokenConsumption int) ([]map[string]any, int, error) {
	if len(chunks) == 0 {
		return nil, 0, nil
	}
	s.progress(0.82, "\n-------------------------------------\nStart to embedding...")
	model, err := s.getEmbeddingModel(s.taskCtx.Tenant.ID, s.taskCtx.KB.EmbdID)
	if err != nil {
		s.progress(-1, fmt.Sprintf("[ERROR]: %v", err))
		return nil, tokenConsumption, err
	}
	texts := PrepareTextsForDataflowEmbedding(chunks)
	batchSize := s.embeddingBatchSize
	if batchSize <= 0 {
		batchSize = 16
	}
	delta := 0.20 / float64(len(texts)/batchSize+1)
	prog := 0.8
	var allVects [][]float64
	for i := 0; i < len(texts); i += batchSize {
		end := i + batchSize
		if end > len(texts) {
			end = len(texts)
		}
		batch := texts[i:end]
		if lim := s.taskCtx.EmbedLimiter; lim != nil {
			if err := lim.Acquire(ctx, 1); err != nil {
				s.progress(-1, fmt.Sprintf("[ERROR]: %v", err))
				return nil, tokenConsumption, err
			}
		}
		vecs, tc, err := encodeTexts(model, batch)
		if err != nil {
			if lim := s.taskCtx.EmbedLimiter; lim != nil {
				lim.Release(1)
			}
			s.progress(-1, fmt.Sprintf("[ERROR]: %v", err))
			return nil, tokenConsumption, err
		}
		if lim := s.taskCtx.EmbedLimiter; lim != nil {
			lim.Release(1)
		}
		allVects = append(allVects, vecs...)
		if tc > math.MaxInt-tokenConsumption {
			return nil, 0, errors.New("embedding token count overflow")
		}
		tokenConsumption += tc
		prog += delta
		s.progress(prog, fmt.Sprintf("%d / %d", i+1, len(texts)/batchSize))
	}
	if len(allVects) != len(chunks) {
		return nil, 0, fmt.Errorf("vector count mismatch: %d vs %d", len(allVects), len(chunks))
	}
	for _, v := range allVects {
		if len(v) == 0 || len(v) != len(allVects[0]) {
			return nil, 0, errors.New("invalid embedding dimensions")
		}
	}
	AttachVectors(chunks, allVects)
	return chunks, tokenConsumption, nil
}

func (s *PipelineExecutor) processChunks(chunks []map[string]any) map[string]any {
	return ProcessChunksForDataflow(
		chunks,
		s.taskCtx.Doc.ID,
		s.taskCtx.Doc.KbID,
		*s.taskCtx.Doc.Name,
		time.Now(),
	)
}

func (s *PipelineExecutor) insertChunks(ctx context.Context, chunks []map[string]any) error {
	baseName := fmt.Sprintf("multirag_%s", s.taskCtx.Tenant.ID)
	if engine.GetEngineType() == engine.EngineInfinity {
		baseName += "_" + s.KB().Name
	}
	for _, ck := range chunks {
		ck["kb_id"] = s.KB().ID
		if _, ok := ck["available_int"]; !ok {
			ck["available_int"] = 1
		}
	}
	if len(chunks) == 0 {
		_, err := s.insertChunksFunc(ctx, chunks, baseName, s.taskCtx.Doc.KbID)
		return err
	}
	bulkSize := s.docBulkSize
	if bulkSize <= 0 {
		bulkSize = len(chunks)
	}
	for b := 0; b < len(chunks); b += bulkSize {
		end := b + bulkSize
		if end > len(chunks) {
			end = len(chunks)
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		failures, err := s.insertChunksFunc(ctx, chunks[b:end], baseName, s.taskCtx.Doc.KbID)
		if err != nil {
			return err
		}
		if len(failures) > 0 {
			return fmt.Errorf("failed to index %d chunks", len(failures))
		}
		if (b/bulkSize)%128 == 0 {
			s.progress(0.8+0.1*float64(b+1)/float64(len(chunks)), "")
		}
	}
	return nil
}

func (s *PipelineExecutor) updateDocumentMetadata(docID string, metadata map[string]any) error {
	builtIn := applyBuiltInMetadata(s.Doc())
	if len(metadata) == 0 && len(builtIn) == 0 {
		return nil
	}
	if _, ok := s.docSvc.(*defaultDocService); ok {
		if err := engine.Get().CreateMetadataStore(s.taskCtx.Ctx, s.Tenant().ID); err != nil {
			return err
		}
	}
	existing, err := s.docSvc.GetDocumentMetadataByID(docID)
	if err != nil {
		return err
	}
	if existing == nil {
		existing = make(map[string]any)
	}
	for k, v := range metadata {
		if _, exists := existing[k]; !exists {
			existing[k] = v
		}
	}
	for key, value := range builtIn {
		existing[key] = value
	}
	return s.docSvc.SetDocumentMetadata(docID, existing)
}

func applyBuiltInMetadata(doc *entity.Document) map[string]any {
	values := map[string]any{}
	if enabled, _ := doc.ParserConfig["enable_metadata"].(bool); !enabled {
		return values
	}
	fields, _ := doc.ParserConfig["built_in_metadata"].([]any)
	for _, raw := range fields {
		item, _ := raw.(map[string]any)
		key, _ := item["key"].(string)
		if key == "" {
			key, _ = item["name"].(string)
		}
		switch key {
		case "file_name":
			if doc.Name != nil {
				values[key] = *doc.Name
			}
		case "update_time":
			values[key] = time.Now().Format("2006-01-02 15:04:05")
		}
	}
	return values
}

func (s *PipelineExecutor) recordPipelineLog(docID, dsl, status string) error {
	var dslMap entity.JSONMap
	if err := json.Unmarshal([]byte(dsl), &dslMap); err != nil {
		return fmt.Errorf("invalid stored pipeline DSL: %w", err)
	}
	log := &entity.PipelineOperationLog{
		ID:              utility.GenerateUUID(),
		TenantID:        s.Tenant().ID,
		KbID:            s.KB().ID,
		DocumentID:      docID,
		PipelineID:      &s.dataflowID,
		PipelineTitle:   s.pipelineTitle,
		TaskType:        string(entity.PipelineTaskTypeParse),
		DSL:             dslMap,
		ParserID:        s.taskCtx.Doc.ParserID,
		DocumentName:    *s.Doc().Name,
		DocumentSuffix:  s.taskCtx.Doc.Suffix,
		DocumentType:    s.taskCtx.Doc.Type,
		SourceFrom:      s.taskCtx.Doc.SourceType,
		OperationStatus: status,
	}
	log.Progress = 1
	if t := s.taskCtx.IngestionTask; t != nil && t.ID == s.dataflowID {
		log.PipelineID = nil
	}
	return s.logCreateFunc(log)
}

func (s *PipelineExecutor) incrementChunkNum(docID, kbID string, chunkNum, tokenConsumption int, duration float64) error {
	if s.chunkCounter == nil {
		return fmt.Errorf("dataflow service: chunk counter is nil")
	}
	return s.chunkCounter.IncrementChunkNum(docID, kbID, chunkNum, tokenConsumption, duration)
}

func (s *PipelineExecutor) progress(prog float64, msg string) {
	if s.progressFunc != nil {
		s.progressFunc(prog, msg)
	}
}

func (s *PipelineExecutor) getEmbeddingModel(tenantID, embdID string) (*models.EmbeddingModel, error) {
	return s.getEmbeddingModelFunc(tenantID, embdID)
}

func hasVectors(chunks []map[string]any) bool {
	for _, ck := range chunks {
		for k := range ck {
			if matchQVec.MatchString(k) {
				return true
			}
		}
	}
	return false
}

var matchQVec = regexp.MustCompile(`^q_\d+_vec$`)

func (s *PipelineExecutor) defaultLoadDSL(ctx context.Context, dataflowID string) (string, string, error) {
	if s == nil || s.taskCtx == nil {
		return "", "", fmt.Errorf("dataflow service: nil task context")
	}
	if dataflowID == "" {
		return "", "", fmt.Errorf("dataflow service: empty dataflow id")
	}
	if t := s.taskCtx.IngestionTask; t != nil {
		for _, key := range []string{"pipeline", "dsl"} {
			value, ok := t.Schema[key]
			if !ok {
				continue
			}
			var raw []byte
			switch v := value.(type) {
			case []byte:
				raw = v
			case string:
				raw = []byte(v)
			default:
				var err error
				raw, err = json.Marshal(v)
				if err != nil {
					return "", "", err
				}
			}
			if !json.Valid(raw) {
				return "", "", errors.New("invalid ingestion DSL")
			}
			return string(raw), dataflowID, nil
		}
	}
	if s.taskCtx.TaskType != "replay" && s.taskCtx.TaskType != "dataflow_rerun" {
		var canvas entity.UserCanvas
		err := dao.DB.WithContext(ctx).Where("id=? AND user_id=?", dataflowID, s.Tenant().ID).Take(&canvas).Error
		if err != nil {
			return "", "", fmt.Errorf("load dataflow canvas %s: %w", dataflowID, err)
		}
		if canvas.Title != nil {
			title := []rune(*canvas.Title)
			value := string(title[:min(32, len(title))])
			s.pipelineTitle = &value
		}
		raw, err := json.Marshal(canvas.DSL)
		if err != nil {
			return "", "", fmt.Errorf("marshal canvas dsl %s: %w", dataflowID, err)
		}
		return string(raw), dataflowID, nil
	}
	var pipelineLog entity.PipelineOperationLog
	if err := dao.DB.WithContext(ctx).Where("id=? AND tenant_id=? AND kb_id=? AND document_id=?", dataflowID, s.Tenant().ID, s.KB().ID, s.Doc().ID).First(&pipelineLog).Error; err != nil {
		return "", "", fmt.Errorf("load pipeline log %s: %w", dataflowID, err)
	}
	raw, err := json.Marshal(pipelineLog.DSL)
	if err != nil {
		return "", "", fmt.Errorf("marshal pipeline log dsl %s: %w", dataflowID, err)
	}
	correctedID := dataflowID
	if pipelineLog.PipelineID != nil && *pipelineLog.PipelineID != "" {
		correctedID = *pipelineLog.PipelineID
	}
	return string(raw), correctedID, nil
}

type tokenizerEmbedder struct{ model *models.EmbeddingModel }

func (e tokenizerEmbedder) MaxTokens() int { return e.model.MaxTokens }
func (e tokenizerEmbedder) Encode(ctx context.Context, texts []string) ([]componentpkg.EmbeddingResult, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	bound := *e.model
	config := *bound.APIConfig
	config.Context = ctx
	bound.APIConfig = &config
	data, err := bound.Embed(texts)
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil || len(data) != len(texts) {
		return nil, errors.New("dataset embedding failed")
	}
	out := make([]componentpkg.EmbeddingResult, len(data))
	for i, item := range data {
		count := item.TokenCount
		// Local TEI has no usage field. Match the fallback for non-tokenizer terminals.
		if count == 0 {
			count = tokenizer.NumTokensFromString(texts[i])
		}
		out[i] = componentpkg.EmbeddingResult{Vector: item.Embedding, TokenCount: count}
	}
	return out, nil
}

func (s *PipelineExecutor) taskScopedComponentFactory() runtime.ComponentFactory {
	return func(name string, params map[string]any) (runtime.Component, error) {
		if strings.EqualFold(name, componentpkg.ComponentNameTokenizer) {
			return componentpkg.NewTokenizerComponentWithBatchSize(params, func(ctx context.Context, kb *entity.Knowledgebase) (componentpkg.Embedder, error) {
				if kb == nil && s.taskCtx.IngestionTask == nil {
					kb = &s.taskCtx.KB
				}
				if kb == nil || kb.ID != s.KB().ID || kb.TenantID != s.Tenant().ID || kb.EmbdID == "" && kb.TenantEmbdID == nil {
					return nil, errors.New("task dataset embedding unavailable")
				}
				model, err := service.IngestionEmbeddingModel(ctx, kb)
				if err != nil {
					return nil, err
				}
				if model.APIConfig == nil {
					return nil, errors.New("missing embedding configuration")
				}
				return tokenizerEmbedder{model}, nil
			}, s.embeddingBatchSize)
		}
		factory, domain, _, ok := runtime.DefaultRegistry.Lookup(name)
		if !ok || domain != runtime.CategoryIngestion && domain != runtime.CategoryShared {
			return nil, fmt.Errorf("invalid ingestion component %q", name)
		}
		return factory(name, params)
	}
}

func (s *PipelineExecutor) defaultRunPipeline(ctx context.Context, dsl string) (map[string]any, string, error) {
	if s == nil || s.taskCtx == nil {
		return nil, dsl, fmt.Errorf("dataflow service: nil task context")
	}

	if t := s.taskCtx.IngestionTask; t != nil {
		ctx = componentpkg.WithTaskDocument(ctx, t.UserID, t.DatasetID, t.DocumentID, service.ResolveIngestionModel)
		ctx = componentpkg.WithPDFVisionModelResolver(ctx, service.ResolveIngestionPDFModel)
	}
	// Use doc ID as pipeline ID if available, otherwise a placeholder
	var options []pipelinepkg.PipelineOption
	pipelineID := "pipeline_" + s.taskCtx.Doc.ID
	if s.taskCtx.IngestionTask != nil && s.taskCtx.IngestionTask.ID != "" {
		pipelineID = s.taskCtx.IngestionTask.ID
		options = append(options, pipelinepkg.WithDocumentID(s.taskCtx.Doc.ID))
	}
	pipe, err := pipelinepkg.NewPipelineFromDSL([]byte(dsl), pipelineID, options...)
	if err != nil {
		return nil, dsl, fmt.Errorf("compile pipeline dsl: %w", err)
	}
	inputs := map[string]any{}
	if s.taskCtx.Doc.ID != "" {
		inputs["doc_id"] = s.taskCtx.Doc.ID
	}
	if s.taskCtx.File != nil {
		inputs["file"] = s.taskCtx.File
	}
	inputs["tenant_id"] = s.taskCtx.Tenant.ID
	inputs["kb_id"] = s.taskCtx.KB.ID
	pipe.WithComponentFactory(s.taskScopedComponentFactory())

	output, err := pipe.Run(ctx, inputs)
	if err != nil {
		return nil, dsl, err
	}
	payload, err := extractDataflowPipelinePayload(dsl, output)
	if err != nil {
		return nil, dsl, err
	}
	return payload, dsl, nil
}

func extractDataflowPipelinePayload(dsl string, out map[string]any) (map[string]any, error) {
	if out == nil {
		return nil, nil
	}
	if _, ok := out["output_format"]; ok {
		return out, nil
	}
	terminalIDs, err := terminalComponentIDsFromDSL([]byte(dsl))
	if err != nil {
		return nil, err
	}
	if len(terminalIDs) != 1 {
		return nil, fmt.Errorf("dataflow pipeline requires exactly 1 terminal, got %d: %v", len(terminalIDs), terminalIDs)
	}
	payload, ok := out[terminalIDs[0]].(map[string]any)
	if !ok {
		return nil, fmt.Errorf("run output missing terminal payload %q", terminalIDs[0])
	}
	return payload, nil
}

// terminalComponentIDsFromDSL walks the execution graph from its entry component(s)
// and returns the sorted ids of reachable components that have no downstream
// connections (terminals / sinks). Disconnected canvas components are not part
// of a run and therefore must not affect terminal selection.
func terminalComponentIDsFromDSL(raw []byte) ([]string, error) {
	var tpl map[string]any
	if err := json.Unmarshal(raw, &tpl); err != nil {
		return nil, fmt.Errorf("unmarshal canvas dsl: %w", err)
	}
	root := tpl
	if nested, ok := tpl["dsl"].(map[string]any); ok {
		root = nested
	}
	components, ok := root["components"].(map[string]any)
	if !ok {
		return nil, fmt.Errorf("canvas dsl missing components map")
	}
	roots := make([]string, 0, 2)
	for id, rawComp := range components {
		comp, ok := rawComp.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("component %q has invalid type %T", id, rawComp)
		}
		if componentName(comp) == "file" || componentName(comp) == "begin" {
			roots = append(roots, id)
		}
	}
	// Minimal/raw DSLs used by older callers may omit component metadata. Keep
	// their historical sink scan rather than inventing an entry point.
	if len(roots) == 0 {
		roots = make([]string, 0, len(components))
		for id := range components {
			roots = append(roots, id)
		}
	}

	reachable := make(map[string]bool, len(components))
	queue := append([]string(nil), roots...)
	for len(queue) > 0 {
		id := queue[0]
		queue = queue[1:]
		if reachable[id] {
			continue
		}
		if _, ok := components[id]; !ok {
			continue
		}
		reachable[id] = true
		comp := components[id].(map[string]any)
		if downstream, ok := comp["downstream"].([]any); ok {
			for _, rawChild := range downstream {
				if child, ok := rawChild.(string); ok {
					queue = append(queue, child)
				}
			}
		}
	}

	terminals := make([]string, 0, len(reachable))
	for id := range reachable {
		comp := components[id].(map[string]any)
		switch downstream := comp["downstream"].(type) {
		case nil:
			terminals = append(terminals, id)
		case []any:
			if len(downstream) == 0 {
				terminals = append(terminals, id)
			}
		default:
			// Non-slice downstream means the component is connected; ignore it here.
		}
	}
	sort.Strings(terminals)
	return terminals, nil
}

func componentName(comp map[string]any) string {
	if obj, ok := comp["obj"].(map[string]any); ok {
		if name, ok := obj["component_name"].(string); ok {
			return strings.ToLower(name)
		}
	}
	if name, ok := comp["name"].(string); ok {
		return strings.ToLower(name)
	}
	return ""
}
