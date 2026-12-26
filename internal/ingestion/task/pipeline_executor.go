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
	"strconv"
	"strings"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	pipelinepkg "multirag/internal/ingestion/pipeline"
	"multirag/internal/service"
	"multirag/internal/storage"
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

type PipelineExecutor struct {
	sink               pipelinepkg.ProgressSink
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

func validatePipelineTaskContext(taskCtx *TaskContext) error {
	if taskCtx == nil {
		return fmt.Errorf("pipeline executor: nil task context")
	}
	if taskCtx.Doc.ID == "" {
		return fmt.Errorf("pipeline executor: empty document id")
	}
	if taskCtx.Doc.KbID == "" {
		return fmt.Errorf("pipeline executor: empty document knowledgebase id")
	}
	if taskCtx.Doc.Name == nil || *taskCtx.Doc.Name == "" {
		return fmt.Errorf("pipeline executor: empty document name")
	}
	if taskCtx.KB.ID == "" || taskCtx.KB.ID != taskCtx.Doc.KbID {
		return fmt.Errorf("pipeline executor: empty knowledgebase id")
	}
	if taskCtx.KB.EmbdID == "" && taskCtx.KB.TenantEmbdID == nil && taskCtx.Tenant.EmbdID == "" && taskCtx.Tenant.TenantEmbdID == nil {
		return fmt.Errorf("pipeline executor: empty embedding model id")
	}
	if taskCtx.Tenant.ID == "" || taskCtx.KB.TenantID != taskCtx.Tenant.ID {
		return fmt.Errorf("pipeline executor: empty tenant id")
	}
	return nil
}

func NewPipelineExecutor(
	taskCtx *TaskContext,
	dataflowID string,
	embeddingBatchSize int,
	docBulkSize int,
) (*PipelineExecutor, error) {
	if err := validatePipelineTaskContext(taskCtx); err != nil {
		return nil, err
	}
	if taskCtx.Ctx == nil {
		taskCtx.Ctx = context.Background()
	}
	if strings.TrimSpace(dataflowID) == "" {
		return nil, fmt.Errorf("pipeline executor: empty dataflow id")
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
	tokenCount, err := GetEmbeddingTokenConsumption(output)
	if err != nil {
		return err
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
	metadata, err := s.processChunks(chunks)
	if err != nil {
		return err
	}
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
			if current.Status != common.IngestionTaskRunning || current.AttemptID != t.AttemptID {
				return context.Canceled
			}
			counter.tx, counter.doc = tx, &doc
			s.logCreateFunc = func(log *entity.PipelineOperationLog) error { return tx.Create(log).Error }
			if err := service.NewIngestionTaskService().MarkCompleted(tx, &current); err != nil {
				return err
			}
			if err := tx.Model(&doc).Updates(map[string]any{"run": entity.TaskStatusDone, "progress": 1, "progress_msg": "Indexing done"}).Error; err != nil {
				return err
			}
			if err := tx.Create(&entity.IngestionTaskLog{TaskID: t.ID, AttemptID: t.AttemptID, Checkpoint: entity.JSONMap{"chunks": len(chunks), "tokens": tokenCount, "status": common.IngestionTaskCompleted}}).Error; err != nil {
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
	texts := PrepareTextsForPipelineEmbedding(chunks)
	batchSize := s.embeddingBatchSize
	if batchSize <= 0 {
		batchSize = 16
	}
	delta := 0.20 / float64(len(texts)/batchSize+1)
	prog := 0.8
	var allVects [][]float64
	for i := 0; i < len(texts); i += batchSize {
		if err := ctx.Err(); err != nil {
			return nil, tokenConsumption, err
		}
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
		s.progress(prog, fmt.Sprintf("%d / %d", end, len(texts)))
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

func (s *PipelineExecutor) processChunks(chunks []map[string]any) (map[string]any, error) {
	return ProcessChunksForPipeline(
		chunks,
		s.taskCtx.Doc.ID,
		s.taskCtx.Doc.KbID,
		*s.taskCtx.Doc.Name,
		time.Now(),
	)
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
		return fmt.Errorf("pipeline executor: chunk counter is nil")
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

var matchQVec = regexp.MustCompile(`^q_\d+_vec$`)

// WithProgressSink attaches a per-run observer to the compiled pipeline.
func (s *PipelineExecutor) WithProgressSink(sink pipelinepkg.ProgressSink) *PipelineExecutor {
	s.sink = sink
	return s
}
