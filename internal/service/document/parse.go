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

package document

import (
	"archive/zip"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/csv"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/cespare/xxhash/v2"
	"github.com/redis/go-redis/v9"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/ingestion/pipeline"
	serverconfig "multirag/internal/server/config"

	coresvc "multirag/internal/service"
	"multirag/internal/utility"
)

const maximumPageNumber = 100000

// BuildDocumentParseTasks reads source ranges once for both Go parse entry points.
func BuildDocumentParseTasks(ctx context.Context, doc *entity.Document, bucket, objectName string, priority int64) ([]*entity.Task, error) {
	ranges, err := parseTaskRanges(ctx, doc, bucket, objectName)
	if err != nil {
		return nil, err
	}
	tasks := make([]*entity.Task, 0, len(ranges))
	for _, pageRange := range ranges {
		tasks = append(tasks, newDocumentParseTask(doc, pageRange.from, pageRange.to, priority))
	}
	return tasks, nil
}

func newDocumentParseTask(doc *entity.Document, fromPage, toPage, priority int64) *entity.Task {
	now := time.Now()
	progressMsg, chunkIDs := "", ""
	digest := parseTaskDigest(doc, fromPage, toPage)
	return &entity.Task{ID: utility.GenerateUUID(), DocID: doc.ID, FromPage: fromPage, ToPage: toPage, Priority: priority, BeginAt: &now, ProgressMsg: &progressMsg, Digest: &digest, ChunkIDs: &chunkIDs}
}

type parsePageRange struct {
	from int64
	to   int64
}

func parseTaskRanges(ctx context.Context, doc *entity.Document, bucket, objectName string) ([]parsePageRange, error) {
	if doc.Type == "pdf" {
		return pdfParseTaskRanges(ctx, doc, bucket, objectName)
	}
	if doc.ParserID == string(entity.ParserTypeTable) {
		return tableParseTaskRanges(ctx, doc, bucket, objectName)
	}
	return []parsePageRange{{from: 0, to: coresvc.MaximumTaskPageNumber}}, nil
}

func pdfParseTaskRanges(ctx context.Context, doc *entity.Document, bucket, objectName string) ([]parsePageRange, error) {
	binary, err := NewDocumentFileService().ReadObject(ctx, bucket, objectName)
	if err != nil {
		return nil, err
	}
	return pdfPageRanges(doc, estimatePDFPageCount(binary)), nil
}

// pdfPageRanges serves the Redis page worker. The NATS worker consumes the
// complete document through its builtin or explicitly selected canvas.
func pdfPageRanges(doc *entity.Document, pages int64) []parsePageRange {
	unknown := pages <= 0
	defaultEnd := int64(maximumPageNumber)
	if unknown {
		pages = coresvc.MaximumTaskPageNumber
		defaultEnd = pages + 1
	}
	if doc.ParserID == string(entity.ParserTypeResume) {
		return []parsePageRange{{from: 0, to: pages}}
	}
	defaultSize := 12
	if doc.ParserID == string(entity.ParserTypePaper) {
		defaultSize = 22
	}
	pageSize := int64(parserConfigInt(doc.ParserConfig, "task_page_size", defaultSize))
	if pageSize <= 0 {
		pageSize = int64(defaultSize)
	}
	layout := strings.TrimSpace(parserConfigString(doc.ParserConfig, "layout_recognize", "DeepDOC"))
	mineru := strings.EqualFold(layout, "MinerU")
	if unknown || doc.ParserID == string(entity.ParserTypeOne) || doc.ParserID == "knowledge_graph" || mineru || parserConfigBool(doc.ParserConfig, "toc_extraction", false) {
		pageSize = coresvc.MaximumTaskPageNumber
	}
	pageRanges := parserConfigPageRanges(doc.ParserConfig, defaultEnd)
	if mineru && len(pageRanges) > 1 {
		// MinerU uploads the source once and filters the requested gaps later.
		span := pageRanges[0]
		for _, part := range pageRanges[1:] {
			span.from = min(span.from, part.from)
			span.to = max(span.to, part.to)
		}
		pageRanges = []parsePageRange{span}
	}
	ranges := make([]parsePageRange, 0)
	for _, configuredRange := range pageRanges {
		start := configuredRange.from - 1
		if start < 0 {
			start = 0
		}
		end := configuredRange.to - 1
		if end > pages {
			end = pages
		}
		for page := start; page < end; page += pageSize {
			to := page + pageSize
			if to > end {
				to = end
			}
			ranges = append(ranges, parsePageRange{from: page, to: to})
		}
	}
	if len(ranges) == 0 {
		ranges = append(ranges, parsePageRange{from: 0, to: coresvc.MaximumTaskPageNumber})
	}
	return ranges
}

func tableParseTaskRanges(ctx context.Context, doc *entity.Document, bucket, objectName string) ([]parsePageRange, error) {
	binary, err := NewDocumentFileService().ReadObject(ctx, bucket, objectName)
	if err != nil {
		return nil, err
	}
	rows := estimateTableRowCount(docName(doc), binary)
	if rows <= 0 {
		return []parsePageRange{{from: 0, to: coresvc.MaximumTaskPageNumber}}, nil
	}
	ranges := make([]parsePageRange, 0, (rows+2999)/3000)
	for row := int64(0); row < int64(rows); row += 3000 {
		to := row + 3000
		if to > int64(rows) {
			to = int64(rows)
		}
		ranges = append(ranges, parsePageRange{from: row, to: to})
	}
	return ranges, nil
}

func parseQueueName(doc *entity.Document, priority int64) string {
	suffix := "common"
	if doc.ParserID == string(entity.ParserTypeResume) {
		suffix = "resume"
	}
	return fmt.Sprintf("te.%d.%s", priority, suffix)
}

func parseTaskDigest(doc *entity.Document, fromPage, toPage int64) string {
	hasher := xxhash.New()
	config := chunkingConfigForDigest(doc)
	keys := make([]string, 0, len(config))
	for key := range config {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		hasher.WriteString(stableString(config[key]))
	}
	hasher.WriteString(doc.ID)
	hasher.WriteString(strconv.FormatInt(fromPage, 10))
	hasher.WriteString(strconv.FormatInt(toPage, 10))
	return fmt.Sprintf("%016x", hasher.Sum64())
}

// DocumentParseTaskMessage preserves the task digest and range supplied to the worker.
func DocumentParseTaskMessage(task *entity.Task) map[string]interface{} {
	beginAt := ""
	if task.BeginAt != nil {
		beginAt = task.BeginAt.Format("2006-01-02 15:04:05")
	}
	digest := ""
	if task.Digest != nil {
		digest = *task.Digest
	}
	return map[string]interface{}{
		"id":        task.ID,
		"doc_id":    task.DocID,
		"from_page": task.FromPage,
		"to_page":   task.ToPage,
		"progress":  task.Progress,
		"priority":  task.Priority,
		"begin_at":  beginAt,
		"digest":    digest,
	}
}

func chunkingConfigForDigest(doc *entity.Document) map[string]interface{} {
	return map[string]interface{}{
		"doc_id":        doc.ID,
		"kb_id":         doc.KbID,
		"parser_id":     doc.ParserID,
		"parser_config": copyParserConfigForDigest(doc.ParserConfig),
	}
}

func copyParserConfigForDigest(config map[string]interface{}) map[string]interface{} {
	copied := make(map[string]interface{}, len(config))
	for key, value := range config {
		if key == "raptor" || key == "graphrag" {
			continue
		}
		copied[key] = value
	}
	return copied
}

func stableString(value interface{}) string {
	binary, err := json.Marshal(value)
	if err != nil {
		return fmt.Sprint(value)
	}
	return string(binary)
}

func parserConfigInt(config map[string]interface{}, key string, fallback int) int {
	value, ok := config[key]
	if !ok || value == nil {
		return fallback
	}
	switch typedValue := value.(type) {
	case int:
		return typedValue
	case int64:
		return int(typedValue)
	case float64:
		return int(typedValue)
	case json.Number:
		if intValue, err := typedValue.Int64(); err == nil {
			return int(intValue)
		}
	case string:
		if intValue, err := strconv.Atoi(strings.TrimSpace(typedValue)); err == nil {
			return intValue
		}
	}
	return fallback
}

func parserConfigString(config map[string]interface{}, key, fallback string) string {
	value, ok := config[key]
	if !ok || value == nil {
		return fallback
	}
	if stringValue, ok := value.(string); ok {
		return stringValue
	}
	return fmt.Sprint(value)
}

func parserConfigBool(config map[string]interface{}, key string, fallback bool) bool {
	value, ok := config[key]
	if !ok || value == nil {
		return fallback
	}
	switch typedValue := value.(type) {
	case bool:
		return typedValue
	case string:
		switch strings.ToLower(strings.TrimSpace(typedValue)) {
		case "true", "1", "yes", "on":
			return true
		case "false", "0", "no", "off":
			return false
		}
	}
	return fallback
}

func parserConfigPageRanges(config map[string]interface{}, defaultEnd int64) []parsePageRange {
	defaultRanges := []parsePageRange{{from: 1, to: defaultEnd}}
	raw, ok := config["pages"]
	if !ok || raw == nil {
		return defaultRanges
	}
	rawRanges, ok := raw.([]interface{})
	if !ok || len(rawRanges) == 0 {
		return defaultRanges
	}

	ranges := make([]parsePageRange, 0, len(rawRanges))
	for _, rawRange := range rawRanges {
		rangeValues, ok := rawRange.([]interface{})
		if !ok || len(rangeValues) < 2 {
			continue
		}
		from, okFrom := toInt64(rangeValues[0])
		to, okTo := toInt64(rangeValues[1])
		if okFrom && okTo && to > from {
			ranges = append(ranges, parsePageRange{from: from, to: to})
		}
	}
	if len(ranges) == 0 {
		return defaultRanges
	}
	return ranges
}

func toInt64(value interface{}) (int64, bool) {
	switch typedValue := value.(type) {
	case int:
		return int64(typedValue), true
	case int64:
		return typedValue, true
	case float64:
		return int64(typedValue), true
	case json.Number:
		intValue, err := typedValue.Int64()
		return intValue, err == nil
	case string:
		intValue, err := strconv.ParseInt(strings.TrimSpace(typedValue), 10, 64)
		return intValue, err == nil
	default:
		return 0, false
	}
}

var pdfPagePattern = regexp.MustCompile(`/Type\s*/Page\b`)

func estimatePDFPageCount(binary []byte) int64 {
	if len(binary) == 0 {
		return 0
	}
	if count := len(pdfPagePattern.FindAll(binary, -1)); count > 0 {
		return int64(count)
	}
	return compressedPDFPageCount(binary)
}

func estimateTableRowCount(name string, binary []byte) int {
	switch strings.ToLower(filepath.Ext(name)) {
	case ".xlsx":
		if rows, err := countXLSXRows(binary); err == nil {
			return rows
		}
	case ".csv", ".tsv", ".txt":
		return countDelimitedRows(name, binary)
	}
	return 0
}

func countDelimitedRows(name string, binary []byte) int {
	reader := csv.NewReader(bytes.NewReader(binary))
	reader.FieldsPerRecord = -1
	reader.ReuseRecord = true
	if strings.EqualFold(filepath.Ext(name), ".tsv") {
		reader.Comma = '\t'
	}
	rows := 0
	for {
		_, err := reader.Read()
		if err == nil {
			rows++
			continue
		}
		if err == io.EOF {
			break
		}
		rows = bytes.Count(binary, []byte{'\n'})
		if len(binary) > 0 && binary[len(binary)-1] != '\n' {
			rows++
		}
		break
	}
	return rows
}

func countXLSXRows(binary []byte) (int, error) {
	zipReader, err := zip.NewReader(bytes.NewReader(binary), int64(len(binary)))
	if err != nil {
		return 0, err
	}
	maxRows := 0
	for _, file := range zipReader.File {
		if !strings.HasPrefix(file.Name, "xl/worksheets/") || !strings.HasSuffix(file.Name, ".xml") {
			continue
		}
		rows, err := countWorksheetRows(file)
		if err != nil {
			return 0, err
		}
		if rows > maxRows {
			maxRows = rows
		}
	}
	return maxRows, nil
}

func countWorksheetRows(file *zip.File) (int, error) {
	reader, err := file.Open()
	if err != nil {
		return 0, err
	}
	defer reader.Close()

	decoder := xml.NewDecoder(reader)
	rows := 0
	for {
		token, err := decoder.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return 0, err
		}
		start, ok := token.(xml.StartElement)
		if ok && start.Name.Local == "row" {
			rows++
		}
	}
	return rows, nil
}

func docName(doc *entity.Document) string {
	if doc.Name == nil {
		return ""
	}
	return *doc.Name
}

// Capture the stored rows, including disabled chunks and vectors, so that a
// partially applied index delete can be compensated independently of SQL.
func (s *DocumentService) parseChunkHistory(ctx context.Context, base, kb string, ids []string) ([]map[string]any, error) {
	var rows []map[string]any
	selected := map[string]bool{}
	for _, id := range ids {
		selected[id] = true
	}
	seen := map[string]bool{}
	for offset := 0; ; {
		page, err := s.docEngine.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{kb}, Filter: map[string]any{"doc_id": ids}, SelectFields: []string{"*"}, Limit: DocumentDeletePageSize, Offset: offset, OrderBy: (&types.OrderByExpr{}).Asc("id"), IncludeUnavailable: true})
		if err != nil {
			return nil, err
		}
		if page == nil || page.Total < 0 || int64(offset+len(page.Chunks)) > page.Total {
			return nil, errors.New("invalid chunk history page")
		}
		for _, row := range page.Chunks {
			id, _ := row["id"].(string)
			doc, _ := row["doc_id"].(string)
			if id == "" || seen[id] || !selected[doc] || row["kb_id"] != kb {
				return nil, errors.New("invalid chunk in document history")
			}
			seen[id] = true
			// ES decorates search hits with transport metadata.
			clean := make(map[string]any, len(row))
			for k, v := range row {
				if !strings.HasPrefix(k, "_") || k == "_id" && s.engineType == serverconfig.EngineElasticsearch {
					clean[k] = v
				}
			}
			rows = append(rows, clean)
		}
		offset += len(page.Chunks)
		if int64(offset) == page.Total {
			return rows, nil
		}
		if len(page.Chunks) == 0 {
			return nil, errors.New("incomplete document chunk history")
		}
	}
}

type IngestDocumentRequest struct {
	DocIDs  []string    `json:"doc_ids" binding:"required"`
	Run     interface{} `json:"run" binding:"required"`
	Delete  bool        `json:"delete"`
	ApplyKB bool        `json:"apply_kb"`
}

// ParseChunks replaces the selected history and uses the same transaction,
// task digests, queue fencing and compensations as documents/ingest.
func (s *DocumentService) ParseChunks(ctx context.Context, userID, datasetID string, req *coresvc.ParseFileRequest) (map[string]any, common.ErrorCode, error) {
	if req == nil || len(req.DocumentIDs) == 0 {
		return nil, common.CodeDataError, errors.New("`document_ids` is required")
	}
	ids, duplicates := coresvc.CheckDuplicateIDs(req.DocumentIDs, "document")
	selected, err := normalizedDocumentDeleteIDs(ids, false)
	if err != nil {
		return nil, common.CodeDataError, errors.New("Empty document id")
	}
	if _, err := AuthorizeDocumentDelete(s.db.WithContext(ctx), datasetID, userID, false); err != nil {
		if errors.Is(err, ErrDocumentDeleteForbidden) {
			return nil, common.CodeOperatingError, coresvc.ErrDatasetAccessDenied
		}
		return nil, common.CodeServerError, errors.New("Document authorization unavailable")
	}
	code, err := s.applyDocumentRun(ctx, userID, map[string][]string{datasetID: selected}, documentRun{run: "1", clear: true, parseChunks: true})
	if err != nil {
		return nil, code, err
	}
	if len(duplicates) > 0 {
		for i := range duplicates {
			duplicates[i] += " "
		}
		return map[string]any{"success_count": len(ids), "errors": duplicates}, common.CodeSuccess, nil
	}
	return nil, common.CodeSuccess, nil
}

// Ingest resolves all document owners before any write. The transaction below
// checks those bindings again while holding the document and dataset locks.
func (s *DocumentService) Ingest(ctx context.Context, userID string, req *IngestDocumentRequest) (common.ErrorCode, error) {
	if req == nil {
		return common.CodeBadRequest, errors.New("Missing ingestion request")
	}
	ids, err := normalizedDocumentDeleteIDs(req.DocIDs, false)
	if err != nil || len(ids) == 0 {
		return common.CodeDataError, errors.New("`doc_ids` is required")
	}
	run := fmt.Sprint(req.Run)
	if run != "0" && run != "1" && run != "2" {
		return common.CodeDataError, errors.New("Invalid run status")
	}
	byKB := map[string][]string{}
	for start := 0; start < len(ids); start += DocumentDeletePageSize {
		page := ids[start:min(start+DocumentDeletePageSize, len(ids))]
		docs, err := s.documentDAO.GetByIDs(ctx, s.db, page)
		if err != nil {
			return common.CodeServerError, errors.New("Document lookup unavailable")
		}
		if len(docs) != len(page) {
			return common.CodeDataError, errors.New("Document not found!")
		}
		for _, d := range docs {
			byKB[d.KbID] = append(byKB[d.KbID], d.ID)
		}
	}
	return s.applyDocumentRun(ctx, userID, byKB, documentRun{run: run, clear: req.Delete, applyKB: req.ApplyKB})
}

type documentRun struct {
	run                                     string
	clear, applyKB, parseChunks, strictStop bool
}

type documentRunBatch struct {
	kb              *entity.Knowledgebase
	documents       []entity.Document
	previous        []entity.Task
	ids             []string
	base            string
	history         []map[string]any
	deleteAttempted bool
}

type parsePublication struct {
	queue     engine.MessageQueue
	actor     string
	ingestion []*entity.IngestionTask
	tasks     []*entity.Task
	messages  []map[string]any
	streams   []string
}

func (p *parsePublication) append(doc *entity.Document, task *entity.Task, msg map[string]any) {
	msg["dataset_commit_id"] = doc.KbID
	p.tasks = append(p.tasks, task)
	p.messages = append(p.messages, msg)
	p.streams = append(p.streams, parseQueueName(doc, task.Priority))
}

// ResolveIngestionPipelineID uses NULL for inheritance. An empty document
// pipeline deliberately selects the local parser, even if the dataset still
// references an older user canvas.
func ResolveIngestionPipelineID(doc *entity.Document, kb *entity.Knowledgebase) string {
	if doc != nil && doc.PipelineID != nil {
		return strings.TrimSpace(*doc.PipelineID)
	}
	if kb != nil && kb.PipelineID != nil {
		return strings.TrimSpace(*kb.PipelineID)
	}
	return ""
}

var ErrPipelineUnavailable = errors.New("Dataset pipeline is unavailable.")

func OwnedPipelineDSL(tx *gorm.DB, tenantID, id string) (entity.JSONMap, error) {
	var row entity.UserCanvas
	err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Select("id", "dsl").Where("id=? AND user_id=? AND canvas_category=?", id, tenantID, "dataflow_canvas").Take(&row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrPipelineUnavailable
	}
	return row.DSL, err
}

func requireOwnedPipeline(tx *gorm.DB, tenantID, id string) error {
	_, err := OwnedPipelineDSL(tx, tenantID, id)
	return err
}

// IngestionBindingDigest fences queued runs without copying document settings
// into the task response. Built-in jobs already store their own immutable DSL.
func IngestionBindingDigest(doc *entity.Document, pipelineID string, dsl entity.JSONMap) (string, error) {
	raw, err := json.Marshal([]any{pipelineID, dsl, doc.ParserConfig, doc.Name})
	if err != nil {
		return "", fmt.Errorf("encode ingestion binding: %w", err)
	}
	return fmt.Sprintf("%x", sha256.Sum256(raw)), nil
}

// BuiltinDocumentDSL returns an isolated canvas for a single document.
// Workers without a stored snapshot apply the same overrides as publishers.
func BuiltinDocumentDSL(doc *entity.Document) (map[string]any, error) {
	if doc == nil || strings.TrimSpace(doc.ParserID) == "" {
		return nil, errors.New("no pipeline_id or parser_id configured")
	}
	dsl, err := pipeline.LoadBuiltinDSL(doc.ParserID)
	if err != nil {
		return nil, err
	}
	nodes, ok := dsl["components"].(map[string]any)
	if !ok {
		return nil, errors.New("invalid ingestion template components")
	}
	overrides := coresvc.FilterPipelineParams(common.ExtractPipelineDefaults(dsl), doc.ParserConfig)
	for id, n := range nodes {
		node, _ := n.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		params, _ := obj["params"].(map[string]any)
		if params == nil {
			continue
		}
		if patch, ok := overrides[id].(map[string]any); ok {
			// Extractors always resolve the model of the current tenant.
			if obj["component_name"] == "Extractor" {
				delete(patch, "llm_id")
			}
			params = common.DeepMergeMaps(params, patch)
			obj["params"] = params
		}
		if common.CanonicalParserID(doc.ParserID) == "general" && obj["component_name"] == "TokenChunker" {
			if delimiters, ok := builtinChildDelimiters(doc.ParserConfig); ok {
				params["children_delimiters"] = delimiters
			}
		}
		for key, target := range coresvc.BuiltinParserKeys(id, obj["component_name"]) {
			if v, ok := doc.ParserConfig[key]; ok {
				params[target] = v
			}
		}
	}

	return dsl, nil
}

var childDelimiterPattern = regexp.MustCompile("(?s)`([^`]+)`|.")
var childDelimiterEscapes = strings.NewReplacer("\\\\", "\\", "\\n", "\n", "\\t", "\t", "\\r", "\r")

// Leave node-level overrides intact when no built-in control was specified.
// Historical documents may store only a delimiter or only the nested form.
func builtinChildDelimiters(cfg map[string]any) ([]string, bool) {
	nested, _ := cfg["parent_child"].(map[string]any)
	enabled, hasFlag := nested["use_parent_child"].(bool)
	if !hasFlag {
		enabled, hasFlag = cfg["enable_children"].(bool)
	}
	delimiter, hasDelimiter := nested["children_delimiter"].(string)
	if !hasDelimiter {
		delimiter, hasDelimiter = cfg["children_delimiter"].(string)
	}
	if !hasFlag && !hasDelimiter {
		return nil, false
	}
	if hasFlag && !enabled {
		return []string{}, true
	}
	if !hasDelimiter && enabled {
		delimiter = "\n"
	}
	var parts []string
	for _, match := range childDelimiterPattern.FindAllStringSubmatch(childDelimiterEscapes.Replace(delimiter), -1) {
		if match[1] != "" {
			parts = append(parts, match[1])
		} else {
			parts = append(parts, match[0])
		}
	}
	return parts, true
}

func (p *parsePublication) prepare(ctx context.Context, tx *gorm.DB, kb *entity.Knowledgebase, doc *entity.Document, parseChunks bool) error {
	flowID := ResolveIngestionPipelineID(doc, kb)
	if flowID == "" && strings.TrimSpace(doc.ParserID) == "" {
		return errors.New("no pipeline_id or parser_id configured")
	}
	if p.queue != nil {
		if _, _, err := NewDocumentFileService(tx).GetDocumentStorageAddress(ctx, doc); err != nil {
			return err
		}
		schema := entity.JSONMap{}
		var canvas entity.JSONMap
		if flowID != "" {
			var err error
			canvas, err = OwnedPipelineDSL(tx, kb.TenantID, flowID)
			if err != nil {
				return err
			}
			schema["pipeline_id"] = flowID
		} else {
			dsl, err := BuiltinDocumentDSL(doc)
			if err != nil {
				return err
			}
			schema["parser_id"] = doc.ParserID
			schema["dsl"] = dsl
		}
		digest, err := IngestionBindingDigest(doc, flowID, canvas)
		if err != nil {
			return err
		}
		schema["binding_digest"] = digest
		p.ingestion = append(p.ingestion, &entity.IngestionTask{ID: utility.GenerateUUID(), DocumentID: doc.ID, UserID: p.actor, DatasetID: kb.ID, Schema: schema, Status: common.IngestionTaskCreated})
		return nil
	}
	if !parseChunks && flowID != "" {
		if err := requireOwnedPipeline(tx, kb.TenantID, flowID); err != nil {
			return err
		}
		task := newDocumentParseTask(doc, 0, coresvc.MaximumTaskPageNumber, 0)
		task.TaskType = "dataflow"
		msg := DocumentParseTaskMessage(task)
		msg["task_type"], msg["kb_id"], msg["tenant_id"], msg["dataflow_id"], msg["file"] = task.TaskType, kb.ID, kb.TenantID, flowID, nil
		p.append(doc, task, msg)
		return nil
	}
	bucket, key, err := NewDocumentFileService(tx).GetDocumentStorageAddress(ctx, doc)
	if err != nil {
		return err
	}
	tasks, err := BuildDocumentParseTasks(ctx, doc, bucket, key, 0)
	if err != nil {
		return err
	}
	for _, task := range tasks {
		p.append(doc, task, DocumentParseTaskMessage(task))
	}
	return nil
}

func (s *DocumentService) applyDocumentRun(ctx context.Context, userID string, byKB map[string][]string, op documentRun) (common.ErrorCode, error) {
	datasets := make([]string, 0, len(byKB))
	for kb := range byKB {
		datasets = append(datasets, kb)
	}
	sort.Strings(datasets)
	batches := make([]*documentRunBatch, 0, len(datasets))
	var receipts []documentCancelReceipt
	publication := parsePublication{actor: userID}
	if engine.GetMessageQueueEngine() != nil {
		if op.run == "1" && s.engineType == serverconfig.EngineMilvus {
			return common.CodeServerError, fmt.Errorf("Go ingestion requires a writable document engine")
		}
		publication.queue = engine.GetMessageQueueEngine()
	}
	var client *redis.Client
	if r := redisengine.Get(); r != nil {
		client = r.GetClient()
	}
	stopper := NewDocumentStopService(s.db, client)
	if s.stopping != nil {
		stopper = s.stopping
	}
	commitAttempted := false
	err := s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		for _, datasetID := range datasets {
			ids := byKB[datasetID]
			sort.Strings(ids)
			docs, tasks, err := LockedDeleteDocuments(tx, datasetID, ids)
			if err != nil {
				return err
			}
			kb, err := AuthorizeDocumentDelete(tx, datasetID, userID, true)
			if err != nil {
				return err
			}
			for _, doc := range docs {
				if op.run != "2" && doc.Status != nil && *doc.Status != "1" {
					return ErrDocumentDeleteForbidden
				}
				running := doc.Run != nil && *doc.Run == "1"
				if op.run != "2" && running {
					return errDocumentAlreadyRunning
				}
			}
			for _, task := range tasks {
				if op.run != "2" && (task.TaskType == "dataflow" || task.TaskType == "dataflow_rerun") && task.Progress >= 0 && task.Progress < 1 {
					return errDocumentAlreadyRunning
				}
			}
			// Lock native jobs even when this server uses the classic queue.
			// A shared document may still have a live worker from another node.
			if op.run != "2" || op.clear {
				if err := dao.LockDocumentIngestions(tx, datasetID, ids, op.clear && op.run != "2"); err != nil {
					if errors.Is(err, dao.ErrDocumentIngestionActive) {
						return errDocumentAlreadyRunning
					}
					return err
				}
			}
			batches = append(batches, &documentRunBatch{kb: kb, documents: docs, previous: tasks, ids: ids})
		}
		// Freeze history before cancellation. This also validates tenant-qualified
		// index names for team members and includes disabled rows and vectors.
		for _, batch := range batches {
			if op.clear {
				if err := s.prepareHistory(ctx, tx, batch); err != nil {
					return err
				}
			}
			if op.clear && op.run == "1" {
				if err := s.prepareDocumentRerunWithDelete(ctx, batch, op, stopper, &receipts); err != nil {
					return err
				}
			}
			if op.run == "2" {
				if err := stopper.cancelLocked(ctx, tx, batch.kb, batch.documents, batch.previous, op.strictStop, &receipts); err != nil {
					return err
				}
			}
			if err := op.updateDocuments(ctx, tx, batch, &publication); err != nil {
				return err
			}
		}
		if len(publication.ingestion) > 0 {
			// An explicit reset retired the previous job under lock. Without
			// a reset, retain the ID for a failed/stopped retry and only
			// replace a completed job when its pipeline has changed.
			if !op.clear {
				for _, task := range publication.ingestion {
					var previous entity.IngestionTask
					err := tx.Where("document_id=? AND dataset_id=? AND status=?", task.DocumentID, task.DatasetID, common.IngestionTaskCompleted).Take(&previous).Error
					if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
						return err
					}
					oldPipeline, _ := previous.Schema["pipeline_id"].(string)
					newPipeline, _ := task.Schema["pipeline_id"].(string)
					if err == nil && oldPipeline != newPipeline {
						if err := tx.Where("id=? AND status=?", previous.ID, common.IngestionTaskCompleted).Delete(&previous).Error; err != nil {
							return err
						}
					}
				}
			}
			if err := coresvc.NewIngestionTaskService().CreateForDocuments(ctx, tx, publication.ingestion); err != nil {
				return err
			}
		}
		if len(publication.tasks) > 0 {
			if err := dao.NewTaskDAO().CreateMany(ctx, tx, publication.tasks); err != nil {
				return err
			}
			// The consumer waits on the dataset commit and rejects missing task IDs.
			if err := redisengine.Get().QueueDatasetTasks(ctx, publication.streams, publication.messages); err != nil {
				return err
			}
		}
		for _, batch := range batches {
			if len(batch.history) == 0 {
				continue
			}
			batch.deleteAttempted = true
			removed, err := s.docEngine.DeleteChunks(ctx, map[string]any{"doc_id": batch.ids}, batch.base, batch.kb.ID)
			if err != nil {
				return err
			}
			if removed != int64(len(batch.history)) {
				return errors.New("document chunk count changed during reparse")
			}
		}
		commitAttempted = true
		return nil
	})
	if err == nil {
		return common.CodeSuccess, nil
	}
	// A COMMIT acknowledgement may be lost after SQL persisted. Never release
	// cancellation fences or restore deleted history over an accepted reset.
	if commitAttempted && len(receipts) > 0 && len(publication.tasks) > 0 {
		// The same SQL transaction inserts every replacement. Only compensate
		// cancellation when a rollback can be independently established.
		var count int64
		if readErr := s.db.WithContext(context.WithoutCancel(ctx)).Model(&entity.Task{}).Where("id=?", publication.tasks[0].ID).Count(&count).Error; readErr != nil || count != 0 {
			return common.CodeServerError, errors.New("Document reparse commit could not be confirmed")
		}
	}
	if commitAttempted && len(publication.ingestion) > 0 {
		// Retries reuse the task ID. Only this attempt can prove our commit.
		delivery := publication.ingestion[0]
		var count int64
		if err := s.db.WithContext(context.WithoutCancel(ctx)).Model(&entity.IngestionTask{}).Where("id=? AND attempt_id=?", delivery.ID, delivery.AttemptID).Count(&count).Error; err != nil || count != 0 {
			return common.CodeServerError, errors.New("Document ingestion commit could not be confirmed")
		}
	}
	if commitAttempted && len(publication.tasks) == 0 && len(publication.ingestion) == 0 {
		if op.run == "2" {
			return common.CodeServerError, ErrDocumentStopUncertain
		}
		return common.CodeServerError, errors.New("Document reset commit could not be confirmed")
	}
	restoreErr := s.restoreRunHistory(context.WithoutCancel(ctx), userID, batches, &publication)
	if restoreErr != nil {
		return common.CodeServerError, errors.New("Failed to restore document index history")
	}
	if len(receipts) > 0 {
		if cleanup := (&DocumentDeleteService{redis: stopper.redis}).compensateDocumentCancellation(receipts); cleanup != nil {
			return common.CodeServerError, errors.New("Failed to compensate document cancellation")
		}
	}
	switch {
	case errors.Is(err, ErrDocumentDeleteForbidden):
		if op.strictStop || op.parseChunks {
			return common.CodeDataError, errors.New("Documents not found in dataset")
		}
		return common.CodeAuthenticationError, errors.New("no authorization")
	case errors.As(err, new(*coresvc.InvalidTaskTransitionError)), errors.As(err, new(*coresvc.TaskStatusConflictError)):
		return common.CodeConflict, errors.New("Document ingestion task state changed")
	case errors.Is(err, ErrDocumentStopInactive), errors.Is(err, errDocumentAlreadyRunning):
		return common.CodeDataError, err
	}
	return common.CodeServerError, errors.New("Failed to submit document parsing")
}

var errDocumentAlreadyRunning = errors.New("Can't parse document that is currently being processed")

func (s *DocumentService) prepareHistory(ctx context.Context, tx *gorm.DB, b *documentRunBatch) error {
	var tokens, chunks int64
	for _, doc := range b.documents {
		if doc.ChunkNum < 0 || doc.TokenNum < 0 || doc.TokenNum > b.kb.TokenNum-tokens || doc.ChunkNum > b.kb.ChunkNum-chunks {
			return errors.New("invalid document counters")
		}
		tokens += doc.TokenNum
		chunks += doc.ChunkNum
	}
	if s.docEngine == nil {
		return errors.New("document engine unavailable")
	}
	b.base = "multirag_" + b.kb.TenantID
	if s.engineType == serverconfig.EngineInfinity {
		b.base += "_" + b.kb.Name
	}
	exists, err := s.docEngine.ChunkStoreExists(ctx, b.base, b.kb.ID)
	if err != nil {
		return err
	}
	if !exists && chunks > 0 {
		return errors.New("document history is unavailable")
	}
	if exists {
		b.history, err = s.parseChunkHistory(ctx, b.base, b.kb.ID, b.ids)
		if err != nil {
			return err
		}
	}
	if tokens != 0 || chunks != 0 {
		return tx.Model(&entity.Knowledgebase{}).Where("id=?", b.kb.ID).Updates(map[string]any{"token_num": gorm.Expr("token_num - ?", tokens), "chunk_num": gorm.Expr("chunk_num - ?", chunks)}).Error
	}
	return nil
}

func (op documentRun) updateDocuments(ctx context.Context, tx *gorm.DB, b *documentRunBatch, p *parsePublication) error {
	kb := b.kb
	table := false
	for i := range b.documents {
		doc := &b.documents[i]
		values := map[string]any{}
		if op.run != "2" {
			values["run"], values["progress"], values["progress_msg"] = op.run, 0, ""
			values["update_time"] = gorm.Expr("GREATEST(COALESCE(update_time,0)+1,?)", time.Now().UnixMilli())
		}
		if op.clear {
			values["token_num"], values["chunk_num"], values["process_duration"] = 0, 0, 0
		}
		if !op.strictStop && (op.clear || op.run == "1") {
			// Preserve analysis/index tasks. The older chunks endpoint manages only
			// ordinary parsing, while ingest can also replace a completed dataflow.
			if err := tx.Where("doc_id=? AND task_type IN ?", doc.ID, op.replacedTaskTypes()).Delete(&entity.Task{}).Error; err != nil {
				return err
			}
		}
		if op.run == "1" {
			if op.applyKB {
				if doc.ParserConfig == nil {
					doc.ParserConfig = entity.JSONMap{}
				}
				doc.ParserConfig["llm_id"] = kb.ParserConfig["llm_id"]
				doc.ParserConfig["enable_metadata"] = false
				doc.ParserConfig["metadata"] = map[string]any{}
				for _, key := range []string{"enable_metadata", "metadata", "built_in_metadata"} {
					if value, ok := kb.ParserConfig[key]; ok {
						doc.ParserConfig[key] = value
					}
				}
				values["parser_config"] = doc.ParserConfig
			}
			values["progress_msg"], values["process_begin_at"] = "Task is queued...", time.Now()
			if err := p.prepare(ctx, tx, kb, doc, op.parseChunks); err != nil {
				return err
			}
			if !op.parseChunks && doc.ParserID == string(entity.ParserTypeTable) && ResolveIngestionPipelineID(doc, kb) == "" {
				table = true
			}
		}
		if len(values) > 0 {
			if err := tx.Model(&entity.Document{}).Where("id=? AND kb_id=?", doc.ID, kb.ID).Updates(values).Error; err != nil {
				return err
			}
		}
	}
	if table && kb.ParserConfig["field_map"] != nil {
		var done int64
		if err := tx.Model(&entity.Document{}).Where("kb_id=? AND run=?", kb.ID, "3").Count(&done).Error; err != nil {
			return err
		}
		if done == 0 {
			delete(kb.ParserConfig, "field_map")
			return tx.Model(&entity.Knowledgebase{}).Where("id=?", kb.ID).Update("parser_config", kb.ParserConfig).Error
		}
	}
	return nil
}

func (s *DocumentService) restoreRunHistory(ctx context.Context, userID string, batches []*documentRunBatch, p *parsePublication) error {
	var failures []error
	for _, b := range batches {
		if !b.deleteAttempted {
			continue
		}
		err := s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
			docs, _, err := LockedDeleteDocuments(tx, b.kb.ID, b.ids)
			if err != nil {
				return err
			}
			if _, err := AuthorizeDocumentDelete(tx, b.kb.ID, userID, true); err != nil {
				return err
			}
			if len(p.tasks) > 0 {
				var count int64
				if err := tx.Model(&entity.Task{}).Where("id=?", p.tasks[0].ID).Count(&count).Error; err != nil {
					return err
				}
				if count > 0 {
					return nil
				}
			}
			for i, d := range docs {
				if prev := b.documents[i].UpdateTime; (d.UpdateTime == nil) != (prev == nil) || (prev != nil && *d.UpdateTime != *prev) {
					return errors.New("document changed during compensation")
				}
			}
			current, err := s.parseChunkHistory(ctx, b.base, b.kb.ID, b.ids)
			if err != nil {
				return err
			}
			present := map[string]bool{}
			for _, row := range current {
				present[row["id"].(string)] = true
			}
			var missing []map[string]any
			for _, row := range b.history {
				if !present[row["id"].(string)] {
					missing = append(missing, row)
				}
			}
			if len(missing) == 0 {
				return nil
			}
			if restorer, ok := s.docEngine.(interface {
				RestoreChunkHistory(context.Context, []map[string]any, string, string) error
			}); ok {
				return restorer.RestoreChunkHistory(ctx, missing, b.base, b.kb.ID)
			}
			failed, err := s.docEngine.InsertChunks(ctx, missing, b.base, b.kb.ID)
			if err == nil && len(failed) > 0 {
				return errors.New("partial document history restore")
			}
			return err
		})
		if err != nil {
			failures = append(failures, err)
		}
	}
	return errors.Join(failures...)
}

func (op documentRun) replacedTaskTypes() []string {
	if op.parseChunks {
		return []string{""}
	}
	return []string{"", "dataflow", "dataflow_rerun"}
}

// PersistIngestion runs under the locked document and task transaction. Restore
// only this task's rows if a bulk request or a later metadata write fails.
func (s *DocumentService) PersistIngestion(ctx context.Context, kb *entity.Knowledgebase, doc *entity.Document, dim int, ids map[string]bool, write func(int, func()) error) error {
	if len(ids) == 0 {
		return write(int(doc.ChunkNum), func() {})
	}
	base := "multirag_" + kb.TenantID
	if s.engineType == serverconfig.EngineInfinity {
		base += "_" + kb.Name
	}
	exists, err := s.docEngine.ChunkStoreExists(ctx, base, kb.ID)
	if err != nil {
		return err
	}
	var before []map[string]any
	if exists {
		before, err = s.parseChunkHistory(ctx, base, kb.ID, []string{doc.ID})
		if err != nil {
			return err
		}
	} else if err = s.docEngine.CreateChunkStore(ctx, base, kb.ID, dim, doc.ParserID); err != nil {
		return err
	}
	var replaced []map[string]any
	for _, row := range before {
		if ids[row["id"].(string)] {
			replaced = append(replaced, row)
		}
	}
	total := len(before) + len(ids) - len(replaced)
	attempted := false
	if err = write(total, func() { attempted = true }); err == nil || !attempted {
		return err
	}
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer cancel()
	keys := make([]string, 0, len(ids))
	for id := range ids {
		keys = append(keys, id)
	}
	_, removeErr := s.docEngine.DeleteChunks(cleanup, map[string]any{"doc_id": doc.ID, "id": keys}, base, kb.ID)
	if removeErr != nil {
		return errors.Join(err, removeErr)
	}
	if len(replaced) > 0 {
		if restorer, ok := s.docEngine.(interface {
			RestoreChunkHistory(context.Context, []map[string]any, string, string) error
		}); ok {
			return errors.Join(err, restorer.RestoreChunkHistory(cleanup, replaced, base, kb.ID))
		}
		failed, restoreErr := s.docEngine.InsertChunks(cleanup, replaced, base, kb.ID)
		if len(failed) > 0 {
			return errors.Join(err, restoreErr, errors.New("failed to restore ingestion history"))
		}
		return errors.Join(err, restoreErr)
	}
	return err
}
