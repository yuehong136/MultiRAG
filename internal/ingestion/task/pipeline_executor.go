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
	docsvc "multirag/internal/service/document"

	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math"
	"regexp"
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
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/ingestion/knowledge_compile"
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
	IncrementChunkNum(ctx context.Context, docID, kbID string, chunkNum, tokenConsumption int, duration float64) error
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
	return docsvc.NewDocumentService().GetDocumentMetadataByID(d.ctx, id, d.userID)
}
func (d *defaultDocService) SetDocumentMetadata(id string, meta map[string]any) error {
	return docsvc.NewDocumentService().SetDocumentMetadata(d.ctx, id, d.userID, meta)
}
func (d *defaultChunkCounter) IncrementChunkNum(ctx context.Context, docID, kbID string, chunkNum, tokenConsumption int, duration float64) error {
	if d.tx == nil || d.doc == nil || d.doc.ID != docID || d.doc.KbID != kbID {
		return fmt.Errorf("missing ingestion transaction")
	}
	return docsvc.NewDocumentService().ApplyDocumentCounts(ctx, d.tx, d.doc, int64(chunkNum), int64(tokenConsumption), duration)
}

type PipelineExecutor struct {
	spreadsheet        map[string]any
	sink               pipelinepkg.ProgressSink
	pipelineDSL        string
	compiled           *compilerRows
	taskCtx            *TaskContext
	dataflowID         string
	pipelineTitle      *string
	embeddingBatchSize int
	docBulkSize        int
	progressFunc       ProgressFunc

	docSvc                docService
	chunkCounter          chunkCounter
	insertChunksFunc      func(ctx context.Context, chunks []map[string]any, baseName string, datasetID string) ([]string, error)
	logCreateFunc         func(ctx context.Context, db *gorm.DB, log *entity.PipelineOperationLog) error
	getEmbeddingModelFunc func(context.Context, *gorm.DB, string, string) (*models.EmbeddingModel, error)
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
		getEmbeddingModelFunc: func(ctx context.Context, db *gorm.DB, _, _ string) (*models.EmbeddingModel, error) {
			return service.IngestionEmbeddingModel(ctx, db, &taskCtx.KB)
		},
	}
	svc.loadDSLFunc = svc.loadDSLFromCanvas
	svc.runPipelineFunc = svc.runPipelineWithDSL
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

func (s *PipelineExecutor) WithLogCreateFunc(f func(ctx context.Context, db *gorm.DB, log *entity.PipelineOperationLog) error) *PipelineExecutor {
	s.logCreateFunc = f
	return s
}

func (s *PipelineExecutor) WithGetEmbeddingModelFunc(f func(tenantID, embdID string) (*models.EmbeddingModel, error)) *PipelineExecutor {
	s.getEmbeddingModelFunc = func(_ context.Context, _ *gorm.DB, tenantID, embdID string) (*models.EmbeddingModel, error) {
		return f(tenantID, embdID)
	}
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

	start := time.Now()
	dsl, correctedID, err := s.loadDSLFunc(ctx, s.dataflowID)
	if err != nil {
		return err
	}
	if correctedID != "" {
		s.dataflowID = correctedID
	}

	s.compiled = &compilerRows{}
	defer func() { s.compiled = nil }()
	pipelineOutput, pipelineDSL, err := s.runPipelineFunc(ctx, dsl)
	if err != nil {
		return err
	}

	if s.taskCtx.Doc.ID == CanvasDebugDocID {
		return nil
	}
	s.pipelineDSL = pipelineDSL
	return s.processOutput(ctx, start, pipelineOutput)
}

// processOutput validates the terminal payload before any external write.
func (s *PipelineExecutor) processOutput(ctx context.Context, start time.Time, output map[string]any) error {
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
		key, _ := chunk["__table_row_key__"].(string)
		delete(chunk, "__table_row_key__")
		if key != "" && s.spreadsheet != nil {
			text = "\x00table:" + key + "\x00" + text
		}
		if kind, exists := chunk["compile_kwd"]; exists && kind != nil && kind != "" {
			restored, err := s.compiled.row(chunk, s.Doc().ID)
			if err != nil {
				return err
			}
			chunk = restored
			chunks[i] = chunk
		} else {
			chunk["id"] = common.ChunkID(s.Doc().ID, text)
		}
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
	table := s.tableMetadata(chunks)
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
	persist := func(db *gorm.DB, total int, markIndexing func()) error {
		if err := s.incrementChunkNum(ctx, s.Doc().ID, s.KB().ID, total, tokenCount, time.Since(start).Seconds()); err != nil {
			return err
		}
		if s.pipelineDSL != "" {
			if err := s.recordPipelineLog(ctx, db, s.Doc().ID, s.pipelineDSL, string(entity.TaskStatusDone)); err != nil {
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
			return s.writeDocumentMetadata(s.Doc().ID, metadata, table)
		})
	}
	if counter, ok := s.chunkCounter.(*defaultChunkCounter); ok {
		t := s.taskCtx.IngestionTask
		if t == nil || t.UserID == "" || t.ID == "" || t.DocumentID != s.Doc().ID || t.DatasetID != s.KB().ID || engine.Get() == nil {
			return errors.New("missing ingestion persistence context")
		}
		store := docsvc.NewDocumentService()
		var event *knowledgecompile.Event
		err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
			var doc entity.Document
			lock := clause.Locking{Strength: "UPDATE"}
			if err := tx.Clauses(lock).Where("id=? AND kb_id=? AND status=?", t.DocumentID, t.DatasetID, "1").Take(&doc).Error; err != nil {
				return err
			}
			kb, err := docsvc.AuthorizeDocumentDelete(tx, t.DatasetID, t.UserID, true)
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
			if err := service.NewIngestionTaskService().MarkCompleted(ctx, tx, &current); err != nil {
				return err
			}
			if err := tx.Model(&doc).Updates(map[string]any{"run": entity.TaskStatusDone, "progress": 1, "progress_msg": "Indexing done"}).Error; err != nil {
				return err
			}
			if err := tx.Create(&entity.IngestionTaskLog{TaskID: t.ID, AttemptID: t.AttemptID, Checkpoint: entity.JSONMap{"chunks": len(chunks), "tokens": tokenCount, "status": common.IngestionTaskCompleted}}).Error; err != nil {
				return err
			}
			event, err = knowledgecompile.Stage(tx, kb.TenantID, kb.ID, doc.ID, kc.StableRowID(t.ID, t.AttemptID), chunks)
			if err != nil {
				return err
			}
			return store.PersistIngestion(ctx, kb, &doc, dimension, seen, func(total int, markIndexing func()) error {
				return persist(tx, total, markIndexing)
			})
		})
		if err != nil {
			return err
		}
		t.Status = common.IngestionTaskCompleted
		knowledgecompile.Notify(ctx, event)
	} else if err := persist(dao.DB, len(chunks), func() {}); err != nil {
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
	model, err := s.getEmbeddingModel(ctx, s.taskCtx.Tenant.ID, s.taskCtx.KB.EmbdID)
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
		vecs, tc, err := encodeTexts(ctx, model, batch)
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
	return s.writeDocumentMetadata(docID, metadata, nil)
}

func (s *PipelineExecutor) writeDocumentMetadata(docID string, metadata, table map[string]any) error {
	builtIn := applyBuiltInMetadata(s.Doc())
	if len(metadata) == 0 && len(table) == 0 && len(builtIn) == 0 {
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
	// Only inferred fields participate in tag merging. In particular, a
	// spreadsheet's typed cells are not tags, even for a text column.
	merged := maps.Clone(existing)
	if merged == nil {
		merged = map[string]any{}
	}
	if len(metadata) > 0 {
		relevant := map[string]any{}
		for key := range metadata {
			if value, ok := existing[key]; ok {
				relevant[key] = value
			}
		}
		fields := utility.UpdateMetadataTo(maps.Clone(metadata), relevant)
		maps.Copy(merged, common.SplitCombinedMetadataValues(fields))
	}
	for key, value := range table {
		if _, present := merged[key]; !present {
			merged[key] = value
		}
	}
	maps.Copy(merged, builtIn)
	return s.docSvc.SetDocumentMetadata(docID, merged)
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

func (s *PipelineExecutor) recordPipelineLog(ctx context.Context, db *gorm.DB, docID, dsl, status string) error {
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
	return s.logCreateFunc(ctx, db, log)
}

func (s *PipelineExecutor) incrementChunkNum(ctx context.Context, docID, kbID string, chunkNum, tokenConsumption int, duration float64) error {
	if s.chunkCounter == nil {
		return fmt.Errorf("pipeline executor: chunk counter is nil")
	}
	return s.chunkCounter.IncrementChunkNum(ctx, docID, kbID, chunkNum, tokenConsumption, duration)
}

func (s *PipelineExecutor) progress(prog float64, msg string) {
	if s.progressFunc != nil {
		s.progressFunc(prog, msg)
	}
}

func (s *PipelineExecutor) getEmbeddingModel(ctx context.Context, tenantID, embdID string) (*models.EmbeddingModel, error) {
	return s.getEmbeddingModelFunc(ctx, pipelineDB(ctx), tenantID, embdID)
}

func pipelineDB(ctx context.Context) *gorm.DB {
	if db := runtime.ComponentDB(ctx); db != nil {
		return db
	}
	return dao.DB
}

var matchQVec = regexp.MustCompile(`^q_\d+_vec$`)

// WithProgressSink attaches a per-run observer to the compiled pipeline.
func (s *PipelineExecutor) WithProgressSink(sink pipelinepkg.ProgressSink) *PipelineExecutor {
	s.sink = sink
	return s
}

func (s *PipelineExecutor) checkIngestionBinding(pipelineID string, dsl entity.JSONMap) error {
	task := s.taskCtx.IngestionTask
	if task == nil {
		return nil
	}
	expected, exists := task.Schema["binding_digest"]
	if !exists {
		// Deliveries published before binding checks keep their prior semantics.
		return nil
	}
	actual, err := docsvc.IngestionBindingDigest(s.Doc(), pipelineID, dsl)
	if err != nil {
		return err
	}
	if expected != actual {
		return errors.New("document ingestion binding changed")
	}
	return nil
}

func (s *PipelineExecutor) loadDSLFromCanvas(ctx context.Context, dataflowID string) (string, string, error) {
	if s == nil || s.taskCtx == nil {
		return "", "", fmt.Errorf("pipeline executor: nil task context")
	}
	if dataflowID == "" {
		return "", "", fmt.Errorf("pipeline executor: empty dataflow id")
	}
	if t := s.taskCtx.IngestionTask; t != nil {
		for _, key := range []string{"pipeline", "dsl"} {
			value, ok := t.Schema[key]
			if !ok {
				continue
			}
			if err := s.checkIngestionBinding("", nil); err != nil {
				return "", "", err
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
		scope := pipelineDB(ctx).Where("user_id=? AND canvas_category=?", s.Tenant().ID, "dataflow_canvas")
		canvas, err := dao.NewUserCanvasDAO().GetByID(ctx, scope, dataflowID)
		if err != nil {
			return "", "", fmt.Errorf("load dataflow canvas %s: %w", dataflowID, err)
		}
		if err := s.checkIngestionBinding(dataflowID, canvas.DSL); err != nil {
			return "", "", err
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
	if err := pipelineDB(ctx).WithContext(ctx).Where("id=? AND tenant_id=? AND kb_id=? AND document_id=?", dataflowID, s.Tenant().ID, s.KB().ID, s.Doc().ID).First(&pipelineLog).Error; err != nil {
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

func (s *PipelineExecutor) runPipelineWithDSL(ctx context.Context, dsl string) (map[string]any, string, error) {
	if s == nil || s.taskCtx == nil {
		return nil, dsl, fmt.Errorf("pipeline executor: nil task context")
	}

	if t := s.taskCtx.IngestionTask; t != nil {
		ctx = componentpkg.WithTaskDocument(ctx, t.UserID, t.DatasetID, t.DocumentID, service.ResolveIngestionModel)
		ctx = componentpkg.WithMediaModelResolver(ctx, s.taskCtx.Tenant.ID, service.ResolveIngestionMediaModel)
		ctx = componentpkg.WithPDFVisionModelResolver(ctx, service.ResolveIngestionPDFModel)
		ctx = componentpkg.WithPDFOCRModelResolver(ctx, service.ResolveIngestionPDFOCR)
		ctx = componentpkg.WithMistralOCRResolver(ctx, service.ResolveIngestionMistralOCR)
		ctx = componentpkg.WithPaddleOCRResolver(ctx, service.ResolveIngestionPaddleOCR)
	}
	// Use doc ID as pipeline ID if available, otherwise a placeholder
	options := []pipelinepkg.PipelineOption{pipelinepkg.WithProgressSink(s.sink)}
	pipelineID := "pipeline_" + s.taskCtx.Doc.ID
	if s.taskCtx.IngestionTask != nil && s.taskCtx.IngestionTask.ID != "" {
		pipelineID = s.taskCtx.IngestionTask.ID
		options = append(options, pipelinepkg.WithDocumentAttempt(s.taskCtx.Doc.ID, s.taskCtx.IngestionTask.AttemptID))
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
	if lang := s.taskCtx.KB.Language; lang != nil {
		inputs["lang"] = *lang
	}
	ctx = componentpkg.WithEmbeddingBatchSize(ctx, s.embeddingBatchSize)

	// A replay uses its saved effective definition, not today's document settings.
	config := map[string]any(s.Doc().ParserConfig)
	modelID := s.Tenant().LLMID
	if id := s.Tenant().TenantLLMID; id != nil && models.IsRegisteredModelID(*id) {
		modelID = *id
	}
	embedding := s.KB().EmbdID
	if id := s.KB().TenantEmbdID; id != nil {
		embedding = *id
	}
	if embedding == "" {
		embedding = s.Tenant().EmbdID
		if id := s.Tenant().TenantEmbdID; id != nil {
			embedding = *id
		}
	}
	scope := kc.Scope{TenantID: s.Tenant().ID, DatasetID: s.KB().ID, DocID: s.Doc().ID, LLMID: modelID, EmbeddingModel: embedding}
	if s.compiled != nil {
		scope.Record = s.compiled.record
	}
	ctx = kc.WithScope(ctx, scope)
	if job := s.taskCtx.IngestionTask; job != nil && job.Schema["parser_id"] != nil {
		// BuiltinDocumentDSL already projected the native parser settings.
		// A previous custom graph may have used the same node IDs.
		config = map[string]any{}
		for _, key := range []string{"table_column_mode", "table_column_roles", "table_column_names", "enable_metadata", "metadata", "built_in_metadata"} {
			if value, ok := s.Doc().ParserConfig[key]; ok {
				config[key] = value
			}
		}
	}
	if s.taskCtx.TaskType == "replay" || s.taskCtx.TaskType == "dataflow_rerun" || s.Doc().ID == CanvasDebugDocID {
		config, modelID = nil, ""
	}
	parameters, err := pipelinepkg.ResolveDocumentParameters(dsl, config, modelID)
	if err != nil {
		return nil, dsl, err
	}
	s.spreadsheet = parameters.Spreadsheet
	output, err := pipe.Run(ctx, inputs, parameters.Overrides)
	if err != nil {
		return nil, dsl, err
	}
	payload, err := pipelinepkg.ExtractPayload(dsl, output)
	if err != nil {
		return nil, dsl, err
	}
	return payload, parameters.Snapshot, nil
}

func (s *PipelineExecutor) tableMetadata(chunks []map[string]any) map[string]any {
	sheet := s.spreadsheet
	if sheet == nil {
		return nil
	}
	names := sheet["column_names"]
	if sheet["column_mode"] == "auto" && (names == nil || emptyNames(names)) {
		found := make(map[string]bool)
		var columns []string
		for _, chunk := range chunks {
			row, _ := chunk["chunk_data"].(map[string]any)
			for key := range row {
				if !found[key] {
					found[key] = true
					columns = append(columns, key)
				}
			}
		}
		names = columns
	}
	return AggregateTableDocMetadata(chunks, map[string]any{
		"table_column_mode": sheet["column_mode"], "table_column_roles": sheet["column_roles"], "table_column_names": names,
	})
}

func emptyNames(value any) bool {
	switch names := value.(type) {
	case []any:
		return len(names) == 0
	case []string:
		return len(names) == 0
	}
	return false
}
