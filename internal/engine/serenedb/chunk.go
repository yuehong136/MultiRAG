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

package serenedb

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/lib/pq"
	"maps"
	"multirag/internal/engine/types"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
)

const defaultVectorSize = 1024

var schemaMu sync.Mutex

func chunkTableDDL(tableName string, vectorSize int) []string {
	if vectorSize <= 0 {
		vectorSize = defaultVectorSize
	}
	cols := make([]string, 0, len(columnOrder)+2)
	for _, c := range columnOrder {
		cols = append(cols, fmt.Sprintf("%s %s", c, columnDDL[c]))
	}
	vec, vecN := rawVectorColumn(vectorSize), normColumn(vectorSize)
	cols = append(cols,
		fmt.Sprintf("%s FLOAT[%d]", vec, vectorSize),
		fmt.Sprintf("%s FLOAT[%d]", vecN, vectorSize))

	fts := make([]string, 0, len(ftsColumns))
	for _, c := range ftsColumns {
		fts = append(fts, fmt.Sprintf("%s %s", c, dictionaryName))
	}
	return []string{
		fmt.Sprintf("CREATE TABLE IF NOT EXISTS %s (%s)", tableName, strings.Join(cols, ", ")),
		dictionaryDDL,
		fmt.Sprintf("CREATE INDEX IF NOT EXISTS %s ON %s "+
			"USING inverted (id, %s, %s ivf (metric = 'ip', quant = 'sq8')) "+
			"WITH (optimize_top_k = 'bm25(1.2, 0.75)')",
			indexRelation(tableName), tableName, strings.Join(fts, ", "), vecN),
	}
}

// A tenant table may already serve another KB. Check the actual catalog
// before declaring it usable, even after a previous interrupted creation.
func (e *Engine) CreateChunkStore(ctx context.Context, baseName, datasetID string, vectorSize int, parserID string) error {
	table := chunkTableName(baseName)
	if !validChunkTable(table) || strings.TrimSpace(datasetID) == "" || vectorSize < 0 || vectorSize > 65535 {
		return errors.New("serenedb: invalid chunk store")
	}
	schemaMu.Lock()
	defer schemaMu.Unlock()
	statements := chunkTableDDL(table, vectorSize)
	if err := e.exec(ctx, statements[0]); err != nil {
		return err
	}
	dim, err := e.chunkDimension(ctx, table)
	if err != nil {
		return err
	}
	if vectorSize != 0 && vectorSize != dim {
		return errors.New("serenedb: incompatible vector dimension")
	}
	for _, statement := range chunkTableDDL(table, dim)[1:] {
		if err := e.exec(ctx, statement); err != nil {
			return err
		}
	}
	return nil
}

func (e *Engine) chunkDimension(ctx context.Context, table string) (int, error) {
	rows, err := e.queryMaps(ctx, "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=$1", table)
	if err != nil {
		return 0, err
	}
	dim := 0
	seen := map[string]bool{}
	for _, row := range rows {
		key, _ := row["column_name"].(string)
		seen[key] = true
		if m := vectorColumnPattern.FindStringSubmatch(key); m != nil {
			if dim > 0 {
				return 0, errors.New("serenedb: ambiguous vector dimension")
			}
			dim, _ = strconv.Atoi(m[1])
		}
	}
	for _, col := range columnOrder {
		if !seen[col] {
			return 0, errors.New("serenedb: incomplete chunk schema")
		}
	}
	if dim <= 0 || dim > 65535 || !seen[normColumn(dim)] {
		return 0, errors.New("serenedb: incomplete vector schema")
	}
	return dim, nil
}

func (e *Engine) DropChunkStore(ctx context.Context, baseName, datasetID string) error {
	if !validChunkTable(baseName) || strings.TrimSpace(datasetID) == "" {
		return errors.New("serenedb: dataset scope required")
	}
	exists, err := e.tableExists(ctx, baseName)
	if err != nil || !exists {
		return err
	}
	return e.exec(ctx, "DELETE FROM "+baseName+" WHERE kb_id=$1", datasetID)
}

func (e *Engine) ChunkStoreExists(ctx context.Context, baseName, datasetID string) (bool, error) {
	if !validChunkTable(baseName) || strings.TrimSpace(datasetID) == "" {
		return false, errors.New("serenedb: invalid chunk store")
	}
	exists, err := e.tableExists(ctx, baseName)
	if err != nil || !exists {
		return false, err
	}
	if _, err := e.chunkDimension(ctx, baseName); err != nil {
		return false, err
	}
	rows, err := e.queryMaps(ctx, "SELECT 1 FROM pg_indexes WHERE schemaname=current_schema() AND tablename=$1 AND indexname=$2", baseName, indexRelation(baseName))
	return len(rows) > 0, err
}

// toFloatSlice coerces a chunk vector value to []float64.
func toFloatSlice(v interface{}) ([]float64, bool) {
	switch val := v.(type) {
	case []float64:
		return val, true
	case []float32:
		out := make([]float64, len(val))
		for i, f := range val {
			out[i] = float64(f)
		}
		return out, true
	case []interface{}:
		out := make([]float64, 0, len(val))
		for _, x := range val {
			switch n := x.(type) {
			case float64:
				out = append(out, n)
			case float32:
				out = append(out, float64(n))
			case int:
				out = append(out, float64(n))
			case json.Number:
				f, err := n.Float64()
				if err != nil {
					return nil, false
				}
				out = append(out, f)
			default:
				return nil, false
			}
		}
		return out, true
	default:
		return nil, false
	}
}

func scopedID(raw any, expected string) bool {
	list, _, err := types.ConditionValues(raw)
	return err == nil && len(list) == 1 && list[0] == expected
}

func columnValue(field string, raw any) (any, error) {
	if raw == nil {
		return nil, nil
	}
	if isJSONColumn(field) {
		if text, ok := raw.(string); ok {
			if !json.Valid([]byte(text)) {
				return nil, errors.New("serenedb: malformed JSON")
			}
			return text, nil
		}
		data, err := json.Marshal(raw)
		if err != nil {
			return nil, err
		}
		return string(data), nil
	}
	if isArrayColumn(field) {
		switch values := raw.(type) {
		case []string:
			return pq.Array(values), nil
		case string:
			return pq.Array([]string{values}), nil
		case []any:
			out := make([]string, len(values))
			for i, v := range values {
				text, ok := v.(string)
				if !ok {
					return nil, errors.New("serenedb: invalid array member")
				}
				out[i] = text
			}
			return pq.Array(out), nil
		}
		return nil, errors.New("serenedb: invalid array")
	}
	return raw, nil
}

func prepareChunkRow(chunk map[string]any, dataset string) ([]string, []any, error) {
	if id, ok := chunk["id"].(string); !ok || strings.TrimSpace(id) == "" {
		return nil, nil, errors.New("serenedb: missing chunk id")
	}
	d := maps.Clone(columnDefaults)
	d["kb_id"] = dataset
	extra := map[string]any{}
	if v := chunk["extra"]; v != nil {
		raw, err := columnValue("extra", v)
		if err != nil || json.Unmarshal([]byte(raw.(string)), &extra) != nil || extra == nil {
			return nil, nil, errors.New("serenedb: invalid extra object")
		}
	}
	for k, v := range chunk {
		if k == "extra" {
			continue
		}
		if k == "kb_id" {
			if !scopedID(v, dataset) {
				return nil, nil, errors.New("serenedb: chunk scope mismatch")
			}
			continue
		}
		if m := vectorColumnPattern.FindStringSubmatch(k); m != nil {
			size, _ := strconv.Atoi(m[1])
			vec, ok := toFloatSlice(v)
			if !ok || !validVector(vec, size) || k != rawVectorColumn(size) {
				return nil, nil, errors.New("serenedb: invalid vector")
			}
			d[k], d[normColumn(size)] = pq.Array(vec), pq.Array(l2Normalize(vec))
			continue
		}
		if strings.HasSuffix(k, "_vec_n") {
			return nil, nil, errors.New("serenedb: reserved vector column")
		}
		if !isKnownColumn(k) {
			extra[k] = v
			continue
		}
		val, err := columnValue(k, v)
		if err != nil {
			return nil, nil, err
		}
		d[k] = val
	}
	if len(extra) > 0 {
		data, err := json.Marshal(extra)
		if err != nil {
			return nil, nil, err
		}
		d["extra"] = string(data)
	}
	cols := slices.Sorted(maps.Keys(d))
	values := make([]any, len(cols))
	for i, k := range cols {
		values[i] = d[k]
	}
	return cols, values, nil
}

func (e *Engine) InsertChunks(ctx context.Context, chunks []map[string]any, baseName, datasetID string) ([]string, error) {
	table := chunkTableName(baseName)
	if !validChunkTable(table) || strings.TrimSpace(datasetID) == "" {
		return nil, errors.New("serenedb: invalid chunk scope")
	}
	if len(chunks) == 0 {
		return []string{}, nil
	}
	type group struct {
		cols []string
		rows [][]any
	}
	groups := map[string]*group{}
	dim := 0
	ids := map[string]bool{}
	for _, chunk := range chunks {
		cols, vals, err := prepareChunkRow(chunk, datasetID)
		if err != nil {
			return nil, err
		}
		id := chunk["id"].(string)
		if ids[id] {
			return nil, errors.New("serenedb: duplicate id in batch")
		}
		ids[id] = true
		for _, field := range cols {
			if m := vectorColumnPattern.FindStringSubmatch(field); m != nil {
				size, _ := strconv.Atoi(m[1])
				if dim != 0 && dim != size {
					return nil, errors.New("serenedb: mixed dimensions")
				}
				dim = size
			}
		}
		key := strings.Join(cols, ",")
		grouped := groups[key]
		if grouped == nil {
			grouped = &group{cols: cols}
			groups[key] = grouped
		}
		grouped.rows = append(grouped.rows, vals)
	}
	ok, err := e.ChunkStoreExists(ctx, table, datasetID)
	if err != nil {
		return nil, err
	}
	if !ok {
		if err := e.CreateChunkStore(ctx, table, datasetID, dim, ""); err != nil {
			return nil, err
		}
	}
	tx, err := e.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	for _, grouped := range groups {
		for batch := range slices.Chunk(grouped.rows, 60000/len(grouped.cols)) {
			if err := writeRows(ctx, tx, table, grouped.cols, batch); err != nil {
				return nil, err
			}
		}
	}
	return []string{}, tx.Commit()
}

func writeRows(ctx context.Context, tx *sql.Tx, table string, cols []string, rows [][]any) error {
	query, args := buildUpsert(table, cols, rows)
	result, err := tx.ExecContext(ctx, query, args...)
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if n != int64(len(rows)) {
		return errors.New("serenedb: refusing cross-dataset overwrite")
	}
	return nil
}

// buildUpsert renders a multi-row INSERT ... ON CONFLICT (id) DO UPDATE for one
// column set. Pure so it can be asserted in tests.
func buildUpsert(tableName string, cols []string, rows [][]interface{}) (string, []interface{}) {
	var args []interface{}
	valueGroups := make([]string, 0, len(rows))
	ph := 1
	for _, row := range rows {
		placeholders := make([]string, len(cols))
		for i := range cols {
			placeholders[i] = "$" + strconv.Itoa(ph)
			ph++
			args = append(args, row[i])
		}
		valueGroups = append(valueGroups, "("+strings.Join(placeholders, ", ")+")")
	}
	updates := make([]string, 0, len(cols))
	for _, c := range cols {
		if c == "id" {
			continue
		}
		updates = append(updates, fmt.Sprintf("%s = EXCLUDED.%s", c, c))
	}
	query := fmt.Sprintf("INSERT INTO %s (%s) VALUES %s ON CONFLICT (id) DO UPDATE SET %s",
		tableName, strings.Join(cols, ", "), strings.Join(valueGroups, ", "), strings.Join(updates, ", "))
	return query + " WHERE " + tableName + ".kb_id = EXCLUDED.kb_id", args
}

func buildUpdateSets(args *arguments, updates map[string]any) ([]string, error) {
	var sets []string
	for _, field := range slices.Sorted(maps.Keys(updates)) {
		v := updates[field]
		if field == "id" || field == "kb_id" || field == "doc_id" {
			return nil, errors.New("serenedb: immutable identity")
		}
		if field == "add" || field == "remove" {
			items, ok := v.(map[string]any)
			if name, single := v.(string); single && field == "remove" {
				items = map[string]any{name: nil}
				ok = true
			}
			if !ok || len(items) == 0 {
				return nil, errors.New("serenedb: invalid array operation")
			}
			for k, val := range items {
				if !isKnownColumn(k) || k == "id" || k == "kb_id" || k == "doc_id" {
					return nil, errors.New("serenedb: invalid target")
				}
				if field == "remove" && val == nil {
					sets = append(sets, k+"=NULL")
					if vectorColumnPattern.MatchString(k) {
						sets = append(sets, k+"_n=NULL")
					}
					continue
				}
				text, ok := val.(string)
				if !ok || !isArrayColumn(k) {
					return nil, errors.New("serenedb: invalid array member")
				}
				f := "array_remove"
				if field == "add" {
					f = "list_append"
				}
				sets = append(sets, fmt.Sprintf("%s=%s(%s,%s::TEXT)", k, f, k, args.bind(text)))
			}
			continue
		}
		if m := vectorColumnPattern.FindStringSubmatch(field); m != nil {
			size, _ := strconv.Atoi(m[1])
			vec, ok := toFloatSlice(v)
			if !ok || !validVector(vec, size) {
				return nil, errors.New("serenedb: invalid vector")
			}
			sets = append(sets, field+"="+args.bind(pq.Array(vec)), normColumn(size)+"="+args.bind(pq.Array(l2Normalize(vec))))
			continue
		}
		if !isKnownColumn(field) {
			return nil, errors.New("serenedb: invalid update field")
		}
		val, err := columnValue(field, v)
		if err != nil {
			return nil, err
		}
		sets = append(sets, field+"="+args.bind(val))
	}
	if len(sets) == 0 {
		return nil, errors.New("serenedb: empty update")
	}
	sort.Strings(sets)
	return sets, nil
}

func (e *Engine) UpdateChunks(ctx context.Context, condition, newValue map[string]any, baseName, datasetID string) error {
	if !validChunkTable(baseName) || len(condition) == 0 {
		return errors.New("serenedb: invalid update scope")
	}
	var args arguments
	sets, err := buildUpdateSets(&args, newValue)
	if err != nil {
		return err
	}
	doc, source := condition["doc_id"]
	status, availability := newValue["available_int"]
	if source && availability && len(newValue) == 1 && fmt.Sprint(status) == "1" {
		// Mothers are context only, even for pre-existing child references.
		args = nil
		parents, err := buildFilters(&args, map[string]any{"doc_id": doc}, []string{datasetID}, false, true)
		if err != nil {
			return err
		}
		sets = []string{"available_int=CASE WHEN id IN (SELECT mom_id FROM " + baseName + " WHERE " + parents + " AND compile_kwd IS NULL AND mom_id IS NOT NULL) THEN 0 ELSE 1 END"}
	}
	where, err := buildFilters(&args, condition, []string{datasetID}, false, true)
	if err != nil {
		return err
	}
	if source && condition["compile_kwd"] == nil {
		where += " AND compile_kwd IS NULL"
	}
	ok, err := e.tableExists(ctx, baseName)
	if err != nil || !ok {
		if err == nil && source && availability {
			return errors.New("serenedb: missing source chunk store")
		}
		return err
	}
	return e.exec(ctx, "UPDATE "+baseName+" SET "+strings.Join(sets, ",")+" WHERE "+where, args...)
}

func (e *Engine) DeleteChunks(ctx context.Context, condition map[string]any, baseName, datasetID string) (int64, error) {
	if !validChunkTable(baseName) || len(condition) == 0 {
		return 0, errors.New("serenedb: invalid delete scope")
	}
	return e.deleteRows(ctx, baseName, condition, []string{datasetID}, false)
}

func (e *Engine) deleteRows(ctx context.Context, table string, condition map[string]any, kbIDs []string, meta bool) (int64, error) {
	var args arguments
	where, err := buildFilters(&args, condition, kbIDs, meta, true)
	if err != nil {
		return 0, err
	}
	ok, err := e.tableExists(ctx, table)
	if err != nil || !ok {
		return 0, err
	}
	res, err := e.db.ExecContext(ctx, "DELETE FROM "+table+" WHERE "+where, args...)
	if err != nil {
		return 0, err
	}
	return res.RowsAffected()
}

func (e *Engine) GetChunk(ctx context.Context, baseName, chunkID string, datasetIDs []string) (any, error) {
	return e.getChunk(ctx, baseName, chunkID, datasetIDs, false)
}

func (e *Engine) GetChunkForManagement(ctx context.Context, baseName, chunkID string, datasetIDs []string) (any, error) {
	return e.getChunk(ctx, baseName, chunkID, datasetIDs, true)
}

func (e *Engine) getChunk(ctx context.Context, table, id string, kbIDs []string, management bool) (any, error) {
	if !validChunkTable(table) {
		return nil, errors.New("serenedb: invalid chunk table")
	}
	var args arguments
	where, err := buildFilters(&args, map[string]any{"id": id}, kbIDs, false, management)
	if err != nil {
		return nil, err
	}
	if !management {
		where += " AND COALESCE(removed_kwd,'N') <> 'Y' AND compile_kwd IS NULL"
	}
	rows, err := e.queryMaps(ctx, "SELECT * FROM "+table+" WHERE "+where, args...)
	if err != nil || len(rows) == 0 {
		return nil, err
	}
	return rowToEntity(rows[0]), nil
}

func (e *Engine) DocumentChunkCount(ctx context.Context, base, kb, doc string) (int64, error) {
	if !validChunkTable(base) || strings.TrimSpace(kb) == "" || strings.TrimSpace(doc) == "" {
		return 0, errors.New("serenedb: invalid count scope")
	}
	ok, err := e.tableExists(ctx, base)
	if err != nil || !ok {
		return 0, err
	}
	var n int64
	err = e.db.QueryRowContext(ctx, "SELECT count(*) FROM "+base+" WHERE kb_id=$1 AND doc_id=$2 AND compile_kwd IS NULL", kb, doc).Scan(&n)
	return n, err
}

// GetSourceParent reads a hidden mother only for an active child still bound
// to it in this document. Ordinary chunk reads must keep it invisible.
func (e *Engine) GetSourceParent(ctx context.Context, table, kb, doc, child, parent string) (map[string]any, error) {
	if !validChunkTable(table) || kb == "" || doc == "" || child == "" || parent == "" || child == parent {
		return nil, errors.New("serenedb: invalid parent scope")
	}
	rows, err := e.queryMaps(ctx, "SELECT p.* FROM "+table+" p JOIN "+table+" c ON p.id=c.mom_id AND p.doc_id=c.doc_id AND p.kb_id=c.kb_id "+
		"WHERE c.kb_id=$1 AND c.doc_id=$2 AND c.id=$3 AND p.id=$4 AND COALESCE(c.available_int,1)=1 "+
		"AND c.compile_kwd IS NULL AND p.compile_kwd IS NULL AND COALESCE(c.removed_kwd,'N')<>'Y' AND COALESCE(p.removed_kwd,'N')<>'Y'", kb, doc, child, parent)
	if err != nil || len(rows) == 0 {
		return nil, err
	}
	return rowToEntity(rows[0]), nil
}
