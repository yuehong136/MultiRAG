package elasticsearch

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"github.com/elastic/go-elasticsearch/v8/esapi"
	"multirag/internal/engine/types"
	"strings"
)

func (e *Engine) CreateChunkStore(ctx context.Context, base, dataset string, vectorSize int, parserID string) error {
	if strings.TrimSpace(dataset) == "" || vectorSize <= 0 {
		return fmt.Errorf("dataset scope and positive vector dimension are required")
	}
	exists, err := e.indexExists(ctx, base)
	if err != nil {
		return err
	}
	if strings.HasPrefix(base, "memory_") {
		if vectorSize > 4096 {
			return fmt.Errorf("memory vector dimension exceeds 4096")
		}
		if _, _, err := types.MemoryMessageAddress(strings.TrimPrefix(base, "memory_"), dataset, 0); err != nil {
			return err
		}
		if exists {
			return e.ensureMemoryMessageVectorMapping(ctx, base, vectorSize)
		}
		raw, err := json.Marshal(getMemoryMessageMapping(vectorSize))
		if err != nil {
			return err
		}
		res, err := (&esapi.IndicesCreateRequest{Index: base, Body: bytes.NewReader(raw)}).Do(ctx, e.client)
		if err != nil {
			return err
		}
		defer res.Body.Close()
		if res.IsError() {
			if present, checkErr := e.indexExists(ctx, base); checkErr == nil && present {
				return e.ensureMemoryMessageVectorMapping(ctx, base, vectorSize)
			}
			return fmt.Errorf("create memory index failed")
		}
		var ack struct{ Acknowledged bool }
		if json.NewDecoder(res.Body).Decode(&ack) != nil || !ack.Acknowledged {
			return fmt.Errorf("memory index not acknowledged")
		}
		return nil
	}
	if exists {
		body, err := json.Marshal(map[string]interface{}{"properties": map[string]interface{}{fmt.Sprintf("q_%d_vec", vectorSize): map[string]interface{}{"type": "dense_vector", "dims": vectorSize, "index": true, "similarity": "cosine"}}})
		if err != nil {
			return err
		}
		res, err := (&esapi.IndicesPutMappingRequest{Index: []string{base}, Body: bytes.NewReader(body)}).Do(ctx, e.client)
		if err != nil {
			return err
		}
		var result struct {
			Acknowledged bool `json:"acknowledged"`
		}
		if err = responseJSON(res, &result); err != nil {
			return err
		}
		if !result.Acknowledged {
			return fmt.Errorf("vector mapping update not acknowledged")
		}
		return nil
	}
	return e.createIndex(ctx, base, "es_mapping.json", vectorSize)
}
func (e *Engine) ChunkStoreExists(ctx context.Context, base, dataset string) (bool, error) {
	if strings.TrimSpace(dataset) == "" {
		return false, fmt.Errorf("dataset scope is required")
	}
	return e.indexExists(ctx, base)
}

// DropChunkStore removes only this dataset from the shared tenant index.
func (e *Engine) DropChunkStore(ctx context.Context, base, dataset string) error {
	_, err := e.DeleteChunks(ctx, map[string]interface{}{}, base, dataset)
	return err
}
func (e *Engine) InsertChunks(ctx context.Context, documents []map[string]interface{}, base, dataset string) ([]string, error) {
	if strings.TrimSpace(dataset) == "" {
		return nil, fmt.Errorf("dataset scope is required")
	}
	if strings.HasPrefix(base, "memory_") {
		if len(documents) != 1 {
			return nil, fmt.Errorf("one memory message required")
		}
		return e.InsertMemoryMessage(ctx, base, dataset, documents[0])
	}
	return e.bulkInsert(ctx, base, documents, dataset)
}

// InsertChunksNoRefresh is the ingestion-only bulk path. The caller must
// refresh this tenant's index before publishing or compensating the write.
func (e *Engine) InsertChunksNoRefresh(ctx context.Context, documents []map[string]any, base, dataset string) ([]string, error) {
	if strings.TrimSpace(dataset) == "" || strings.HasPrefix(base, "memory_") {
		return nil, fmt.Errorf("document dataset scope is required")
	}
	return e.writeBulk(ctx, base, documents, dataset, "")
}

// RefreshChunks covers all touched shards, including those absent from the last
// batch. An unallocated replica can be counted in total without being active.
func (e *Engine) RefreshChunks(ctx context.Context, base string) error {
	if base == "_all" || strings.HasPrefix(base, "memory_") {
		return fmt.Errorf("an exact document index is required")
	}
	if err := validateIndex(base); err != nil {
		return err
	}
	res, err := (&esapi.IndicesRefreshRequest{Index: []string{base}}).Do(ctx, e.client)
	if err != nil {
		return err
	}
	if res.IsError() {
		res.Body.Close()
		return fmt.Errorf("chunk refresh failed: HTTP %d", res.StatusCode)
	}
	var result struct {
		Error  json.RawMessage `json:"error"`
		Shards struct {
			Total      int               `json:"total"`
			Successful int               `json:"successful"`
			Failed     *int              `json:"failed"`
			Failures   []json.RawMessage `json:"failures"`
		} `json:"_shards"`
	}
	if err := responseJSON(res, &result); err != nil {
		return err
	}
	if len(result.Error) > 0 && string(result.Error) != "null" {
		return fmt.Errorf("chunk refresh was rejected")
	}
	shards := result.Shards
	if shards.Failed == nil || *shards.Failed != 0 || len(shards.Failures) != 0 || shards.Successful <= 0 || shards.Total < shards.Successful {
		return fmt.Errorf("chunk refresh did not confirm all active shards")
	}
	return nil
}

// RestoreChunkHistory puts a deleted hit back under its original physical ID.
// Older writers used a different physical ID for the same public chunk ID.
func (e *Engine) RestoreChunkHistory(ctx context.Context, rows []map[string]any, base, dataset string) error {
	docs := make([]map[string]any, 0, len(rows))
	identities := make(map[string]string, len(rows))
	for _, row := range rows {
		id, ok := row["id"].(string)
		physical, _ := row["_id"].(string)
		if !ok || id == "" || physical == "" || row["kb_id"] != dataset {
			return fmt.Errorf("invalid dataset chunk snapshot")
		}
		identities[storedID(dataset, id)] = physical
		doc := make(map[string]any, len(row)-1)
		for key, value := range row {
			if key != "_id" {
				doc[key] = value
			}
		}
		docs = append(docs, doc)
	}
	_, err := e.bulkInsert(ctx, base, docs, dataset, identities)
	return err
}

func (e *Engine) UpdateChunks(ctx context.Context, condition, newValue map[string]interface{}, base, dataset string) error {
	if strings.HasPrefix(base, "memory_") {
		return e.updateSingleMemoryMessage(ctx, base, dataset, condition, newValue)
	}
	query, err := scopeQuery(condition, dataset)
	if err != nil {
		return err
	}
	if len(newValue) == 0 {
		return fmt.Errorf("empty chunk update")
	}
	if doc, ok := condition["doc_id"].(string); ok && doc != "" && len(condition) == 1 {
		if status, ok := newValue["available_int"].(int); ok {
			for field := range newValue {
				switch field {
				case "available_int", "docnm_kwd", "title_tks", "title_sm_tks":
				default:
					return fmt.Errorf("invalid availability update field %q", field)
				}
			}
			return e.updateDocumentAvailability(ctx, base, sourceChunks(query), status, newValue)
		}
	}
	// Rename a tag in one scoped update. Treating "add" as a normal field
	// would drop the old tag and persist a literal "add" object instead.
	if raw, found := newValue["add"]; found {
		add, _ := raw.(map[string]any)
		remove, _ := newValue["remove"].(map[string]any)
		from, _ := remove["tag_kwd"].(string)
		to, _ := add["tag_kwd"].(string)
		if len(add) != 1 || len(remove) != 1 || len(newValue) != 2 || from == "" || to == "" || condition["tag_kwd"] != from {
			return fmt.Errorf("invalid tag replacement")
		}
		script := map[string]any{"lang": "painless", "source": `
            def tags=ctx._source.tag_kwd;
            if (tags instanceof List) {
                tags.removeIf(item -> item == params.old);
                if (!tags.contains(params.next)) { tags.add(params.next); }
            } else if (tags == params.old) {
                ctx._source.tag_kwd=params.next;
            }
        `, "params": map[string]any{"old": from, "next": to}}
		_, err = e.byQuery(ctx, base, query, script, true)
		return err
	}
	fields := map[string]interface{}{}
	remove := map[string]interface{}{}
	// A string remove operand deletes the entire field (dataset pagerank).
	if field, ok := newValue["remove"].(string); ok {
		if len(newValue) != 1 || field != "pagerank_fea" {
			return fmt.Errorf("invalid field removal")
		}
		script := map[string]interface{}{"lang": "painless", "source": "ctx._source.remove(params.field)", "params": map[string]interface{}{"field": field}}
		_, err = e.byQuery(ctx, base, query, script, true)
		return err
	}
	for k, v := range newValue {
		if k == "remove" {
			var ok bool
			remove, ok = v.(map[string]interface{})
			if !ok {
				return fmt.Errorf("invalid remove operation")
			}
			for field, value := range remove {
				if field == "id" || field == "kb_id" || !types.ValidFieldName(field) {
					return fmt.Errorf("invalid remove field")
				}
				if _, _, err = types.ConditionValues(value); err != nil {
					return err
				}
			}
			continue
		}
		if k == "id" || k == "kb_id" || !types.ValidFieldName(k) {
			return fmt.Errorf("invalid chunk update field %q", k)
		}
		fields[k] = v
	}
	if len(fields) == 0 && len(remove) == 0 {
		return fmt.Errorf("empty chunk update")
	}
	script := map[string]interface{}{"lang": "painless", "source": `for (def entry : params.remove.entrySet()) { def key=entry.getKey(); if (ctx._source[key] instanceof List) { def value=entry.getValue(); ctx._source[key].removeIf(item -> item == value); } else if (ctx._source[key] != null) { def parts=ctx._source[key].splitOnToken('###'); def kept=new ArrayList(); for (def part : parts) { if (part != entry.getValue()) { kept.add(part); } } ctx._source[key]=String.join('###', kept); } } ctx._source.putAll(params.fields);`, "params": map[string]interface{}{"fields": fields, "remove": remove}}
	count, err := e.byQuery(ctx, base, query, script, true)
	if _, point := condition["id"].(string); err == nil && point && condition["doc_id"] != nil && count != 1 {
		return fmt.Errorf("expected one scoped chunk update, got %d", count)
	}
	return err
}
func (e *Engine) DeleteChunks(ctx context.Context, condition map[string]interface{}, base, dataset string) (int64, error) {
	query, err := scopeQuery(condition, dataset)
	if err != nil {
		return 0, err
	}
	exists, err := e.indexExists(ctx, base)
	if err != nil || !exists {
		return 0, err
	}
	return e.byQuery(ctx, base, query, nil, false)
}

// A document-level enable or repair must not turn derived rows into
// retrievable source chunks. Plain chunks may store an explicit empty kind.
func sourceChunks(query map[string]any) map[string]any {
	return map[string]any{"bool": map[string]any{
		"filter": []any{query},
		"should": []any{
			map[string]any{"term": map[string]any{"compile_kwd": ""}},
			map[string]any{"bool": map[string]any{"must_not": []any{map[string]any{"exists": map[string]any{"field": "compile_kwd"}}}}},
		},
		"minimum_should_match": 1,
	}}
}

// DocumentChunkCount includes disabled rows so same-state retries repair drift.
func (e *Engine) DocumentChunkCount(ctx context.Context, base, dataset, id string) (int64, error) {
	exists, err := e.ChunkStoreExists(ctx, base, dataset)
	if err != nil || !exists {
		return 0, err
	}
	query, err := scopeQuery(map[string]any{"doc_id": id}, dataset)
	if err != nil {
		return 0, err
	}
	page, err := e.searchPage(ctx, []string{base}, map[string]any{"query": sourceChunks(query), "track_total_hits": true, "size": 0}, false)
	if err != nil {
		return 0, err
	}
	return page.Hits.Total.Value, nil
}

// A legacy parent may have no mom_id itself. Read every scoped relationship
// before enabling any rows, keeping referenced parents hidden.
func (e *Engine) updateDocumentAvailability(ctx context.Context, base string, query map[string]any, status int, fields map[string]any) error {
	if status != 0 && status != 1 {
		return fmt.Errorf("invalid availability")
	}
	parents := map[string]bool{}
	var count, total int64
	err := e.walkPIT(ctx, []string{base}, map[string]any{"query": query, "_source": []string{"id", "mom_id"}}, false, func(page *SearchResponse) (bool, error) {
		total = page.Hits.Total.Value
		for _, hit := range page.Hits.Hits {
			if id, ok := hit.Source["id"].(string); !ok || id == "" {
				return false, fmt.Errorf("missing chunk identity")
			}
			if raw := hit.Source["mom_id"]; raw != nil {
				parent, ok := raw.(string)
				if !ok {
					return false, fmt.Errorf("invalid chunk parent")
				}
				if parent != "" {
					parents[parent] = true
				}
			}
			count++
		}
		return count == total, nil
	})
	if err != nil {
		return err
	}
	if count == 0 || count != total {
		return fmt.Errorf("incomplete document availability snapshot")
	}
	script := map[string]any{"lang": "painless", "source": "ctx._source.putAll(params.fields); ctx._source.available_int = params.parents.containsKey(ctx._source.id) ? 0 : params.status", "params": map[string]any{"parents": parents, "status": status, "fields": fields}}
	updated, err := e.byQuery(ctx, base, query, script, true)
	if err == nil && updated != count {
		return fmt.Errorf("incomplete document availability update")
	}
	return err
}
