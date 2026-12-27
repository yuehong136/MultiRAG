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

package infinity

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"os"

	"strings"

	infinity "github.com/infiniflow/infinity-go-sdk"
	"go.uber.org/zap"

	"multirag/internal/common"
	"multirag/internal/engine/types"
	"multirag/internal/utility"
)

// CreateMetadataStore creates the document metadata table
func (e *infinityEngine) CreateMetadataStore(ctx context.Context, tenantID string) error {
	if strings.TrimSpace(tenantID) == "" {
		return fmt.Errorf("tenant is required")
	}
	indexName := buildMetadataTableName(tenantID)
	// Get database
	db, release, err := e.client.checkoutDatabase(ctx, "CreateMetadataStore")
	if err != nil {
		return fmt.Errorf("Failed to get database: %w", err)
	}
	defer release()

	return e.createMetadataStore(ctx, db, indexName)
}

func (e *infinityEngine) createMetadataStore(ctx context.Context, db *infinity.Database, indexName string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	exists, err := tableExistsIn(db, indexName)
	if err != nil {
		return fmt.Errorf("Failed to check if table exists: %w", err)
	}
	if exists {
		return fmt.Errorf("metadata table '%s' already exists", indexName)
	}

	// Use configured doc_meta mapping file
	fpMapping, err := utility.FindConfFileInProject(e.docMetaMappingFileName)
	if err != nil {
		return err
	}

	schemaData, err := os.ReadFile(fpMapping)
	if err != nil {
		return fmt.Errorf("Failed to read mapping file: %w", err)
	}

	var schema map[string]fieldInfo
	if err := json.Unmarshal(schemaData, &schema); err != nil {
		return fmt.Errorf("Failed to parse mapping file: %w", err)
	}

	// Build column definitions
	var columns infinity.TableSchema
	for fieldName, fieldInfo := range schema {
		col := infinity.ColumnDefinition{
			Name:     fieldName,
			DataType: fieldInfo.Type,
			Default:  fieldInfo.Default,
		}
		columns = append(columns, &col)
	}

	// Create table
	_, err = db.CreateTable(indexName, columns, infinity.ConflictTypeIgnore)
	if err != nil {
		return fmt.Errorf("Failed to create doc meta table: %w", err)
	}
	common.Debug("Infinity created doc meta table", zap.String("tableName", indexName))

	// Get table for creating indexes
	table, err := db.GetTable(indexName)
	if err != nil {
		return fmt.Errorf("Failed to get table: %w", err)
	}

	// Create secondary index on id
	_, err = table.CreateIndex(
		fmt.Sprintf("idx_%s_id", indexName),
		infinity.NewIndexInfo("id", infinity.IndexTypeSecondary, nil),
		infinity.ConflictTypeIgnore,
		"",
	)
	if err != nil {
		return fmt.Errorf("Failed to create secondary index on id: %w", err)
	}

	// Create secondary index on kb_id
	_, err = table.CreateIndex(
		fmt.Sprintf("idx_%s_kb_id", indexName),
		infinity.NewIndexInfo("kb_id", infinity.IndexTypeSecondary, nil),
		infinity.ConflictTypeIgnore,
		"",
	)
	if err != nil {
		return fmt.Errorf("Failed to create secondary index on kb_id: %w", err)
	}

	return nil
}

// InsertMetadata inserts document metadata into tenant's metadata table
// Table name format: multirag_doc_meta_{tenant_id}
// Auto-create the table if it doesn't exist
// Replace existing metadata with same id and kb_id
func (e *infinityEngine) InsertMetadata(ctx context.Context, metadata []map[string]interface{}, tenantID string) ([]string, error) {
	if strings.TrimSpace(tenantID) == "" {
		return nil, fmt.Errorf("tenant is required")
	}
	if len(metadata) == 0 {
		return []string{}, nil
	}
	seen := map[string]bool{}
	for _, m := range metadata {
		id, ok := m["id"].(string)
		if !ok || strings.TrimSpace(id) == "" {
			return nil, fmt.Errorf("metadata id is required")
		}
		kb, ok := m["kb_id"].(string)
		if !ok || strings.TrimSpace(kb) == "" {
			return nil, fmt.Errorf("metadata kb_id is required")
		}
		key := kb + "\x00" + id
		if seen[key] {
			return nil, fmt.Errorf("duplicate metadata id")
		}
		seen[key] = true
		if _, err := decodeMetadataFields(m["meta_fields"]); err != nil {
			return nil, err
		}
	}

	tableName := buildMetadataTableName(tenantID)
	common.Info("InfinityConnection.InsertMetadata called", zap.String("tableName", tableName), zap.Int("metaCount", len(metadata)))

	db, release, err := e.client.checkoutDatabase(ctx, "InsertMetadata")
	if err != nil {
		return nil, fmt.Errorf("Failed to get database: %w", err)
	}
	defer release()

	table, err := db.GetTable(tableName)
	if err != nil {
		// Table doesn't exist, try to create it
		if !isMissingTable(err) {
			return nil, fmt.Errorf("Failed to get table %s: %w", tableName, err)
		}

		// Create metadata table
		if createErr := e.createMetadataStore(ctx, db, tableName); createErr != nil {
			return nil, fmt.Errorf("Failed to create metadata table: %w", createErr)
		}

		table, err = db.GetTable(tableName)
		if err != nil {
			return nil, fmt.Errorf("Failed to get table after creation: %w", err)
		}
	}

	// Transform metadata - convert meta_fields map to JSON string
	insertMetadata := make([]map[string]interface{}, len(metadata))
	for i, m := range metadata {
		d := make(map[string]interface{})
		for k, v := range m {
			if k == "meta_fields" {
				d["meta_fields"] = utility.ConvertMapToJSONString(v)
			} else {
				d[k] = v
			}
		}
		insertMetadata[i] = d
	}

	// Delete existing metadata with same id and kb_id, then insert new
	if len(insertMetadata) > 0 {
		idList := make([]string, len(insertMetadata))
		for i, m := range insertMetadata {
			// Escape single quotes in values to prevent SQL injection
			docID, literalErr := filterLiteral(m["id"].(string))
			if literalErr != nil {
				return nil, literalErr
			}
			kbID, literalErr := filterLiteral(m["kb_id"].(string))
			if literalErr != nil {
				return nil, literalErr
			}
			idList[i] = fmt.Sprintf("(id = %s AND kb_id = %s)", docID, kbID)
		}
		filter := strings.Join(idList, " OR ")
		common.Debug(fmt.Sprintf("Deleting existing metadata with filter: %s", filter))
		delResp, delErr := table.Delete(filter)
		if delErr != nil {
			return nil, fmt.Errorf("failed to replace existing metadata: %w", delErr)
		} else if delResp.DeletedRows > 0 {
			common.Info(fmt.Sprintf("Deleted %d existing metadata entries", delResp.DeletedRows))
		}
	}

	// Insert metadata
	_, err = table.Insert(insertMetadata)
	if err != nil {
		return nil, fmt.Errorf("Failed to insert metadata: %w", err)
	}

	common.Info("InfinityConnection.InsertMetadata result", zap.String("tableName", tableName), zap.Int("metaCount", len(metadata)))
	return []string{}, nil
}

// UpdateMetadata updates or inserts document metadata in tenant's metadata table.
// The CLI entry point for merging keys is parseDevSetMeta in internal/cli/dev_parser.go.
// If a row with the given docID and kbID exists, it merges the new metadata with existing
// (new keys win). If no row exists, it inserts a new row.
// Table name format: multirag_doc_meta_{tenant_id}
func (e *infinityEngine) UpdateMetadata(ctx context.Context, docID string, kbID string, metaFields map[string]interface{}, tenantID string) error {
	if strings.TrimSpace(tenantID) == "" || strings.TrimSpace(docID) == "" || strings.TrimSpace(kbID) == "" {
		return fmt.Errorf("tenant, document and dataset are required")
	}
	if _, err := decodeMetadataFields(metaFields); err != nil {
		return err
	}
	tableName := buildMetadataTableName(tenantID)
	db, release, err := e.client.checkoutDatabase(ctx, "UpdateMetadata")
	if err != nil {
		return err
	}
	defer release()
	table, err := db.GetTable(tableName)
	if err != nil {
		return err
	}
	filter, err := strictFilterFromCondition(map[string]interface{}{"id": docID, "kb_id": kbID}, nil)
	if err != nil {
		return err
	}
	result, err := table.Output([]string{"id", "kb_id", "meta_fields"}).Filter(filter).Limit(2).ToResult()
	if err != nil {
		return fmt.Errorf("metadata read failed: %w", err)
	}
	rows, ok := result.(*infinity.QueryResult)
	if !ok || rows == nil {
		return fmt.Errorf("invalid metadata result")
	}
	count := len(rows.Data["id"])
	if count > 1 {
		return fmt.Errorf("duplicate metadata rows")
	}
	rows.Data["meta_fields"], err = decodeMetadataColumn(rows.Data["meta_fields"], count)
	if err != nil {
		return err
	}
	if count > 1 || len(rows.Data["kb_id"]) != count || len(rows.Data["meta_fields"]) != count {
		return fmt.Errorf("duplicate or malformed metadata rows")
	}
	merged := map[string]interface{}{}
	if count == 1 {
		if rows.Data["id"][0] != docID || rows.Data["kb_id"][0] != kbID {
			return fmt.Errorf("metadata scope mismatch")
		}
		merged, err = decodeMetadataFields(rows.Data["meta_fields"][0])
		if err != nil {
			return err
		}
	}
	for k, v := range metaFields {
		merged[k] = v
	}
	raw, err := json.Marshal(merged)
	if err != nil {
		return err
	}
	if count == 1 {
		_, err = table.Update(filter, map[string]interface{}{"meta_fields": string(raw)})
	} else {
		_, err = table.Insert(map[string]interface{}{"id": docID, "kb_id": kbID, "meta_fields": string(raw)})
	}
	return err
}
func decodeMetadataFields(value interface{}) (map[string]interface{}, error) {
	var fields map[string]interface{}
	switch v := value.(type) {
	case map[string]interface{}:
		fields = make(map[string]interface{}, len(v))
		for k, x := range v {
			fields[k] = x
		}
	case string:
		var err error
		fields, err = decodeMetadataJSON([]byte(v))
		if err != nil {
			return nil, fmt.Errorf("invalid stored metadata JSON: %w", err)
		}
	case []byte:
		var err error
		fields, err = decodeMetadataJSON(v)
		if err != nil {
			return nil, fmt.Errorf("invalid stored metadata JSON: %w", err)
		}
	default:
		return nil, fmt.Errorf("metadata must be an object")
	}
	if fields == nil {
		return nil, fmt.Errorf("metadata must be an object")
	}
	if _, err := json.Marshal(fields); err != nil {
		return nil, err
	}
	return fields, nil
}

func decodeMetadataJSON(raw []byte) (map[string]interface{}, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var fields map[string]interface{}
	if err := decoder.Decode(&fields); err != nil {
		return nil, err
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return nil, fmt.Errorf("metadata JSON contains trailing data")
	}
	return fields, nil
}

// The pinned SDK leaves JSON columns as one length-prefixed byte vector. Split
// it by row before consumers validate identities; never merge neighboring rows.
func decodeMetadataColumn(values []interface{}, count int) ([]interface{}, error) {
	if len(values) == 1 {
		if raw, ok := values[0].([]byte); ok {
			if json.Valid(raw) {
				if count != 1 {
					return nil, fmt.Errorf("incomplete metadata column")
				}
				object, err := decodeMetadataFields(raw)
				if err != nil {
					return nil, err
				}
				return []interface{}{object}, nil
			}
			decoded := make([]interface{}, 0, count)
			for len(raw) > 0 {
				if len(raw) < 4 {
					return nil, fmt.Errorf("truncated metadata length prefix")
				}
				length := uint64(binary.LittleEndian.Uint32(raw[:4]))
				raw = raw[4:]
				if length == 0 || length > uint64(len(raw)) {
					return nil, fmt.Errorf("invalid metadata length prefix")
				}
				object, err := decodeMetadataFields(raw[:int(length)])
				if err != nil {
					return nil, err
				}
				decoded = append(decoded, object)
				raw = raw[int(length):]
			}
			if len(decoded) != count {
				return nil, fmt.Errorf("metadata row count mismatch")
			}
			return decoded, nil
		}
	}
	if len(values) != count {
		return nil, fmt.Errorf("incomplete metadata column")
	}
	decoded := make([]interface{}, count)
	for i, value := range values {
		fields, err := decodeMetadataFields(value)
		if err != nil {
			return nil, err
		}
		decoded[i] = fields
	}
	return decoded, nil
}

// SearchMetadata reads the tenant directory directly; metadata tables have no
// chunk visibility, token or vector columns.
func (e *infinityEngine) SearchMetadata(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if req == nil || len(req.IndexNames) != 1 || !strings.HasPrefix(req.IndexNames[0], "multirag_doc_meta_") || len(req.MatchExprs) != 0 {
		return nil, fmt.Errorf("expected one tenant metadata table")
	}
	name := req.IndexNames[0]
	if err := validateStoreName(name); err != nil {
		return nil, err
	}
	if e.client == nil || e.client.pool == nil {
		return nil, fmt.Errorf("Infinity client is unavailable")
	}
	conditions := []string{}
	if req.KbIDs != nil {
		if len(req.KbIDs) == 0 {
			return &types.SearchResult{Chunks: []map[string]interface{}{}}, nil
		}
		scope, err := strictFilterFromCondition(map[string]interface{}{"kb_id": req.KbIDs}, nil)
		if err != nil {
			return nil, err
		}
		conditions = append(conditions, scope)
	}
	if len(req.Filter) > 0 {
		filter, err := strictFilterFromCondition(req.Filter, nil)
		if err != nil {
			return nil, err
		}
		conditions = append(conditions, filter)
	}
	db, release, err := e.client.checkoutDatabase(ctx, "SearchMetadata")
	if err != nil {
		return nil, fmt.Errorf("get metadata database: %w", err)
	}
	defer release()
	tbl, err := db.GetTable(name)
	if err != nil {
		return nil, fmt.Errorf("get metadata table %s: %w", name, err)
	}
	columns := req.SelectFields
	if len(columns) == 0 {
		columns = []string{"*"}
	}
	onlyFields := len(columns) == 1 && columns[0] == "meta_fields"
	if onlyFields {
		columns = []string{"meta_fields", "id"}
	}
	query := tbl.Output(columns)
	if len(conditions) > 0 {
		query = query.Filter(strings.Join(conditions, " AND "))
	}
	if req.OrderBy != nil && len(req.OrderBy.Fields) > 0 {
		var order [][2]interface{}
		for _, field := range req.OrderBy.Fields {
			direction := infinity.SortTypeAsc
			if field.Type == types.SortDesc {
				direction = infinity.SortTypeDesc
			}
			order = append(order, [2]interface{}{field.Field, direction})
		}
		query = query.Sort(order)
	}
	limit := req.Limit
	if limit <= 0 {
		limit = 30
	}
	query = query.Limit(limit)
	if req.Offset > 0 {
		query = query.Offset(req.Offset)
	}
	df, err := query.Option(map[string]interface{}{"total_hits_count": true}).ToDataFrame()
	if err != nil {
		return nil, fmt.Errorf("search metadata table %s: %w", name, err)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	// The pinned Thrift SDK may concatenate the JSON column into a single
	// length-prefixed buffer. Use the length of an ordinary column for alignment.
	count := -1
	for col, values := range df.ColumnData {
		if col == "meta_fields" {
			continue
		}
		if count != -1 && count != len(values) {
			return nil, fmt.Errorf("inconsistent metadata column lengths")
		}
		count = len(values)
	}
	if fields, ok := df.ColumnData["meta_fields"]; ok {
		if count < 0 {
			return nil, fmt.Errorf("metadata query requires a row identity column with meta_fields")
		}
		df.ColumnData["meta_fields"], err = decodeMetadataColumn(fields, count)
		if err != nil {
			return nil, err
		}
	}
	records := make([]map[string]interface{}, max(0, count))
	for i := range records {
		records[i] = make(map[string]interface{}, len(df.ColumnData))
	}
	for col, values := range df.ColumnData {
		if onlyFields && col == "id" {
			continue
		}
		if col == "ROW_ID" {
			col = "row_id()"
		}
		for i, value := range values {
			records[i][col] = value
		}
	}
	total, err := infinitySearchTotal(df.ExtraInfo, len(records))
	if err != nil {
		return nil, err
	}
	return &types.SearchResult{Chunks: records, Total: total}, nil
}
