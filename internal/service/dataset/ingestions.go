package dataset

import (
	"context"
	"errors"
	"strings"
	"time"
	"unicode"

	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func (s *DatasetService) ingestionScope(ctx context.Context, datasetID, userID string) (*entity.Knowledgebase, error) {
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, coresvc.ErrDatasetAccessDenied
	}
	return kb, err
}

func (s *DatasetService) GetIngestionSummary(ctx context.Context, datasetID, userID string) (map[string]any, error) {
	kb, err := s.ingestionScope(ctx, datasetID, userID)
	if err != nil {
		return nil, err
	}
	status, err := s.documentDAO.GetParsingStatusByKBIDs(ctx, dao.DB, []string{datasetID})
	if err != nil {
		return nil, err
	}
	return map[string]any{"doc_num": kb.DocNum, "chunk_num": kb.ChunkNum, "token_num": kb.TokenNum, "status": status[datasetID]}, nil
}

func (s *DatasetService) ListIngestionLogs(ctx context.Context, datasetID, userID string, q dao.IngestionQuery) (map[string]any, error) {
	if err := q.Validate(); err != nil {
		return nil, err
	}
	kb, err := s.ingestionScope(ctx, datasetID, userID)
	if err != nil {
		return nil, err
	}
	rows, total, err := dao.NewPipelineOperationLogDAO().List(ctx, dao.DB, datasetID, kb.TenantID, q)
	if err != nil {
		return nil, err
	}
	items := make([]map[string]any, 0, len(rows))
	for i := range rows {
		items = append(items, ingestionLogMap(&rows[i], q.LogType == "file"))
	}
	return map[string]any{"logs": items, "total": total}, nil
}

func (s *DatasetService) GetIngestionLog(ctx context.Context, datasetID, userID, id string) (map[string]any, error) {
	kb, err := s.ingestionScope(ctx, datasetID, userID)
	if err != nil {
		return nil, err
	}
	row, err := dao.NewPipelineOperationLogDAO().Get(ctx, dao.DB, datasetID, kb.TenantID, id)
	if err != nil {
		return nil, err
	}
	return ingestionLogMap(row, true), nil
}

func ingestionTime(t *time.Time) any {
	if t == nil {
		return nil
	}
	return t.Format("2006-01-02 15:04:05")
}

func ingestionLogMap(row *entity.PipelineOperationLog, full bool) map[string]any {
	status := row.OperationStatus
	if status == "done" || status == "DONE" {
		status = string(entity.TaskStatusDone)
	}
	result := map[string]any{"id": row.ID, "tenant_id": row.TenantID, "kb_id": row.KbID, "progress": row.Progress, "progress_msg": row.ProgressMsg, "process_begin_at": ingestionTime(row.ProcessBeginAt), "process_duration": row.ProcessDuration, "task_type": row.TaskType, "operation_status": status, "avatar": row.Avatar, "status": row.Status, "create_time": row.CreateTime, "create_date": ingestionTime(row.CreateDate), "update_time": row.UpdateTime, "update_date": ingestionTime(row.UpdateDate)}
	if full {
		for key, value := range map[string]any{"document_id": row.DocumentID, "pipeline_id": row.PipelineID, "pipeline_title": row.PipelineTitle, "parser_id": row.ParserID, "document_name": row.DocumentName, "document_suffix": row.DocumentSuffix, "document_type": row.DocumentType, "source_from": row.SourceFrom, "dsl": ingestionDefinition(row.DSL)} {
			result[key] = value
		}
	}
	return result
}

// ingestionDefinition returns a detached history view. Old rows may still
// carry a worker's inputs and debug outputs in both components and the graph.
// Only remove execution fields at their known locations. Parser fields and
// variable names such as "file" and "state" are valid static configuration.
func ingestionDefinition(dsl entity.JSONMap) map[string]any {
	if _, ok := dsl["components"]; !ok {
		if inner, ok := dsl["dsl"].(map[string]any); ok {
			dsl = inner
		}
	}
	definition := copyIngestionValue(map[string]any(dsl)).(map[string]any)
	for _, key := range []string{"answer", "history", "messages", "memory", "retrieval", "reference", "trace", "result", "text", "html", "markdown", "json"} {
		delete(definition, key)
	}
	clean := func(value any) map[string]any {
		record, _ := value.(map[string]any)
		for key := range record {
			switch key {
			case "outputs", "inputs", "debug_inputs", "custom_header", "file", "files", "blob", "state", "chunks":
				delete(record, key)
			default:
				if strings.HasPrefix(key, "sys.") {
					delete(record, key)
				}
			}
		}
		return record
	}
	clean(definition)
	clean(definition["globals"])
	components, _ := definition["components"].(map[string]any)
	for _, value := range components {
		component := clean(value)
		clean(component["params"])
		clean(clean(component["obj"])["params"])
	}
	nodes, _ := clean(definition["graph"])["nodes"].([]any)
	for _, node := range nodes {
		data := clean(clean(node)["data"])
		clean(data["form"])
	}
	return definition
}

// Match the saved workflow redaction in agent/persondata_input.py, including
// old spellings that contain spaces, underscores or hyphens.
func copyIngestionValue(value any) any {
	switch v := value.(type) {
	case entity.JSONMap:
		return copyIngestionValue(map[string]any(v))
	case map[string]any:
		out := make(map[string]any, len(v))
		kind, _ := v["type"].(string)
		kind = strings.Map(func(r rune) rune {
			if r == '_' || r == '-' || unicode.IsSpace(r) {
				return -1
			}
			return unicode.ToLower(r)
		}, kind)
		for k, item := range v {
			if k == "value" && kind == "persondata" {
				out[k] = "[PERSON_DATA_DECRYPTED]"
			} else {
				out[k] = copyIngestionValue(item)
			}
		}
		return out
	case []any:
		out := make([]any, len(v))
		for i, item := range v {
			out[i] = copyIngestionValue(item)
		}
		return out
	default:
		return value
	}
}
