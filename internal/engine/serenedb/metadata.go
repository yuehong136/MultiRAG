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
	"maps"
	"slices"
	"strings"
	"time"

	"github.com/lib/pq"

	"multirag/internal/engine/types"
)

func (e *Engine) CreateMetadataStore(ctx context.Context, tenant string) error {
	table := buildMetadataTableName(tenant)
	if !validMetadataTable(table) {
		return errors.New("serenedb: invalid metadata table")
	}
	schemaMu.Lock()
	defer schemaMu.Unlock()
	fields := make([]string, 0, len(docMetaColumnOrder))
	for _, name := range docMetaColumnOrder {
		fields = append(fields, name+" "+docMetaDDL[name])
	}
	return e.exec(ctx, "CREATE TABLE IF NOT EXISTS "+table+" ("+strings.Join(fields, ",")+")")
}

func (e *Engine) MetadataStoreExists(ctx context.Context, tenant string) (bool, error) {
	table := buildMetadataTableName(tenant)
	if !validMetadataTable(table) {
		return false, errors.New("serenedb: invalid metadata table")
	}
	return e.tableExists(ctx, table)
}

func (e *Engine) DropMetadataStore(ctx context.Context, tenant string) error {
	table := buildMetadataTableName(tenant)
	if !validMetadataTable(table) {
		return errors.New("serenedb: invalid metadata table")
	}
	return e.exec(ctx, "DROP TABLE IF EXISTS "+table)
}

func (e *Engine) InsertMetadata(ctx context.Context, metadata []map[string]any, tenant string) ([]string, error) {
	table := buildMetadataTableName(tenant)
	if !validMetadataTable(table) {
		return nil, errors.New("serenedb: invalid metadata table")
	}
	rows := make([][]any, 0, len(metadata))
	ids := map[string]bool{}
	for _, record := range metadata {
		id, _ := record["id"].(string)
		kb, _ := record["kb_id"].(string)
		fields, ok := record["meta_fields"].(map[string]any)
		if !ok || fields == nil || ids[id] || strings.TrimSpace(id) == "" || strings.TrimSpace(kb) == "" {
			return nil, errors.New("serenedb: invalid metadata row")
		}
		ids[id] = true
		payload, err := json.Marshal(fields)
		if err != nil {
			return nil, err
		}
		rows = append(rows, []any{id, kb, string(payload)})
	}
	if len(rows) == 0 {
		return []string{}, nil
	}
	if err := e.CreateMetadataStore(ctx, tenant); err != nil {
		return nil, err
	}
	tx, err := e.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	for batch := range slices.Chunk(rows, 20000) {
		if err := writeRows(ctx, tx, table, docMetaColumnOrder, batch); err != nil {
			return nil, err
		}
	}
	return []string{}, tx.Commit()
}

func (e *Engine) UpdateMetadata(ctx context.Context, id, kb string, fields map[string]any, tenant string) error {
	_, err := e.InsertMetadata(ctx, []map[string]any{{"id": id, "kb_id": kb, "meta_fields": fields}}, tenant)
	return err
}

// SereneDB lacks SELECT FOR UPDATE. Compare the exact old JSON value so
// independent writers change only their own keys. A missing row is inserted
// only if it is still missing. A concurrent delete cannot be overwritten.
func (e *Engine) PatchMetadata(ctx context.Context, id, kb string, fields map[string]any, removed []string, tenant string) error {
	table := buildMetadataTableName(tenant)
	if !validMetadataTable(table) || strings.TrimSpace(id) == "" || strings.TrimSpace(kb) == "" {
		return errors.New("serenedb: invalid metadata identity")
	}
	for attempt := range 12 {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After((2 << min(attempt-1, 5)) * time.Millisecond):
			}
		}
		var existing, raw string
		err := e.db.QueryRowContext(ctx, "SELECT kb_id,meta_fields::VARCHAR FROM "+table+" WHERE id=$1", id).Scan(&existing, &raw)
		missing := errors.Is(err, sql.ErrNoRows)
		if err != nil && !missing {
			return err
		}
		if !missing && existing != kb {
			return errors.New("serenedb: metadata scope mismatch")
		}
		if missing && len(fields) == 0 {
			return nil
		}
		current := map[string]any{}
		if !missing {
			decoder := json.NewDecoder(strings.NewReader(raw))
			decoder.UseNumber()
			if decoder.Decode(&current) != nil || current == nil {
				return errors.New("serenedb: invalid metadata object")
			}
		}
		for _, key := range removed {
			delete(current, key)
		}
		maps.Copy(current, fields)
		data, err := json.Marshal(current)
		if err != nil {
			return err
		}
		var result sql.Result
		switch {
		case missing:
			result, err = e.db.ExecContext(ctx, "INSERT INTO "+table+" (id,kb_id,meta_fields) VALUES($1,$2,$3::JSON) ON CONFLICT (id) DO NOTHING", id, kb, string(data))
		case len(current) == 0:
			result, err = e.db.ExecContext(ctx, "DELETE FROM "+table+" WHERE id=$1 AND kb_id=$2 AND meta_fields::VARCHAR=$3::TEXT", id, kb, raw)
		default:
			result, err = e.db.ExecContext(ctx, "UPDATE "+table+" SET meta_fields=$1::JSON WHERE id=$2 AND kb_id=$3 AND meta_fields::VARCHAR=$4::TEXT", string(data), id, kb, raw)
		}
		var conflict *pq.Error
		if errors.As(err, &conflict) && (conflict.Code == "40001" || conflict.Code == "23505") {
			continue
		}
		if err != nil {
			return err
		}
		n, err := result.RowsAffected()
		if err != nil {
			return err
		}
		if n == 1 {
			return nil
		}
	}
	return errors.New("serenedb: concurrent metadata update did not settle")
}

func (e *Engine) DeleteMetadataKeys(ctx context.Context, id, kb string, keys []string, tenant string) error {
	return e.PatchMetadata(ctx, id, kb, nil, keys, tenant)
}

func (e *Engine) DeleteMetadata(ctx context.Context, condition map[string]any, tenant string) (int64, error) {
	table := buildMetadataTableName(tenant)
	if !validMetadataTable(table) {
		return 0, errors.New("serenedb: invalid metadata table")
	}
	values, _, err := types.ConditionValues(condition["kb_id"])
	if err != nil {
		return 0, err
	}
	ids := make([]string, len(values))
	for i, v := range values {
		ids[i], _ = v.(string)
	}
	return e.deleteRows(ctx, table, condition, ids, true)
}

// ScanMetadata keeps a single statement snapshot while delivering bounded
// pages to the service. Closing the iterator on errors releases the connection.
func (e *Engine) ScanMetadata(ctx context.Context, req *types.SearchRequest, visit func([]map[string]any) error) error {
	if req == nil || len(req.IndexNames) != 1 || !validMetadataTable(req.IndexNames[0]) || visit == nil || req.Limit <= 0 || req.Offset != 0 || len(req.MatchExprs) > 0 || req.Kind != types.SearchKindDefault {
		return errors.New("serenedb: invalid metadata scan")
	}
	table := req.IndexNames[0]
	var args arguments
	where, err := buildFilters(&args, req.Filter, req.KbIDs, true, true)
	if err != nil {
		return err
	}
	ok, err := e.tableExists(ctx, table)
	if err != nil || !ok {
		return err
	}
	rows, err := e.db.QueryContext(ctx, "SELECT id,kb_id,meta_fields FROM "+table+" WHERE "+where+" ORDER BY kb_id,id", args...)
	if err != nil {
		return err
	}
	defer rows.Close()
	limit := min(req.Limit, 1000)
	batch := make([]map[string]any, 0, limit)
	for rows.Next() {
		var id, kb string
		var payload []byte
		if err := rows.Scan(&id, &kb, &payload); err != nil {
			return err
		}
		var fields map[string]any
		if json.Unmarshal(payload, &fields) != nil || fields == nil {
			return errors.New("serenedb: invalid metadata object")
		}
		batch = append(batch, map[string]any{"id": id, "kb_id": kb, "meta_fields": fields})
		if len(batch) == limit {
			if err := visit(batch); err != nil {
				return err
			}
			batch = make([]map[string]any, 0, limit)
		}
	}
	if err := rows.Err(); err != nil {
		return err
	}
	if len(batch) > 0 {
		if err := visit(batch); err != nil {
			return err
		}
	}
	return ctx.Err()
}
