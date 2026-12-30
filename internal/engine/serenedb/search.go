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
	"errors"
	"fmt"
	"html"
	"math"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"

	"multirag/internal/engine/types"
)

type parsedMatch struct {
	textQuery    string
	textTopN     int
	vector       []float64
	vectorTopN   int
	vectorWeight float64
	threshold    *float64
}

func parseMatchExprs(exprs []any, limit int) (parsedMatch, error) {
	pm := parsedMatch{vectorWeight: 0.95}
	var fusion bool
	for _, expression := range exprs {
		switch expr := expression.(type) {
		case string:
			if pm.textQuery != "" {
				return pm, errors.New("serenedb: duplicate text query")
			}
			pm.textQuery = stripESQuery(expr)
			if pm.textQuery == "" {
				return pm, errors.New("serenedb: empty text query")
			}
		case *types.MatchTextExpr:
			if expr == nil || pm.textQuery != "" || expr.TopN < 0 {
				return pm, errors.New("serenedb: invalid text query")
			}
			raw := expr.MatchingText
			if raw == "" {
				raw, _ = expr.ExtraOptions["original_query"].(string)
			}
			pm.textQuery = stripESQuery(raw)
			if pm.textQuery == "" {
				return pm, errors.New("serenedb: empty text query")
			}
			pm.textTopN = expr.TopN
		case *types.MatchDenseExpr:
			if expr == nil || pm.vector != nil || expr.TopN < 0 || !validVector(expr.EmbeddingData, len(expr.EmbeddingData)) {
				return pm, errors.New("serenedb: invalid query vector")
			}
			if expr.VectorColumnName != "" && expr.VectorColumnName != rawVectorColumn(len(expr.EmbeddingData)) {
				return pm, errors.New("serenedb: inconsistent vector dimension")
			}
			switch strings.ToLower(expr.DistanceType) {
			case "", "cosine", "ip":
			default:
				return pm, errors.New("serenedb: unsupported distance")
			}
			pm.vector, pm.vectorTopN = expr.EmbeddingData, expr.TopN
			for _, k := range []string{"similarity", "threshold"} {
				if v, ok := expr.ExtraOptions[k]; ok {
					val, err := strconv.ParseFloat(fmt.Sprint(v), 64)
					if err != nil || math.IsNaN(val) || math.IsInf(val, 0) {
						return pm, errors.New("serenedb: invalid threshold")
					}
					pm.threshold = &val
					break
				}
			}
		case *types.FusionExpr:
			if expr == nil || fusion || expr.Method != "weighted_sum" {
				return pm, errors.New("serenedb: unsupported fusion")
			}
			fusion = true
			params, ok := expr.FusionParams["weights"].(string)
			pair := strings.Split(params, ",")
			if !ok || len(pair) != 2 {
				return pm, errors.New("serenedb: two fusion weights required")
			}
			lexical, err1 := strconv.ParseFloat(strings.TrimSpace(pair[0]), 64)
			semantic, err2 := strconv.ParseFloat(strings.TrimSpace(pair[1]), 64)
			sum := lexical + semantic
			if err1 != nil || err2 != nil || lexical < 0 || semantic < 0 || sum == 0 || math.IsInf(sum, 0) || math.IsNaN(sum) {
				return pm, errors.New("serenedb: invalid fusion weights")
			}
			pm.vectorWeight = semantic / sum
		default:
			return pm, errors.New("serenedb: unsupported query")
		}
	}
	if fusion && (pm.vector == nil || pm.textQuery == "") {
		return pm, errors.New("serenedb: incomplete fusion")
	}
	if pm.textTopN == 0 {
		pm.textTopN = limit
	}
	if pm.vectorTopN == 0 {
		pm.vectorTopN = limit
	}
	return pm, nil
}

func searchFilters(args *arguments, req *types.SearchRequest, metadata bool) (string, error) {
	management, err := req.ExplicitVisibility()
	if err != nil {
		return "", err
	}
	where, err := buildFilters(args, req.Filter, req.KbIDs, metadata, management)
	if err != nil {
		return "", err
	}
	if !metadata && !management {
		where += " AND COALESCE(removed_kwd,'N') <> 'Y'"
		if _, ok := req.Filter["compile_kwd"]; !ok {
			where += " AND compile_kwd IS NULL"
		}
	}
	return where, nil
}

func buildFulltextSQL(table, where string, pm parsedMatch, args *arguments) string {
	idx := indexRelation(table)
	return fmt.Sprintf("SELECT id, BM25(%s.tableoid) AS s FROM %s WHERE %s AND %s @@ %s ORDER BY s DESC LIMIT %d", idx, idx, where, lexScoredCol, args.bind(pm.textQuery), pm.textTopN)
}

func buildVectorSQL(table, where string, pm parsedMatch, args *arguments) string {
	// Limit ANN candidates first. A threshold inside the ANN scan becomes
	// a radius query. Compare the original similarity before adding pagerank.
	ann := fmt.Sprintf("SELECT id, %s <#> %s AS distance FROM %s WHERE %s ORDER BY distance LIMIT %d", normColumn(len(pm.vector)), vectorLiteral(pm.vector), indexRelation(table), where, pm.vectorTopN)
	filter := "distance IS NOT NULL"
	if pm.threshold != nil {
		filter = "-distance >= " + args.bind(*pm.threshold) + "::DOUBLE PRECISION"
	}
	return "SELECT id,-distance AS sim FROM (" + ann + ") candidates WHERE " + filter
}

func buildFusionSQL(table, where string, pm parsedMatch, args *arguments) string {
	var ctes []string
	if pm.textQuery != "" {
		ctes = append(ctes, "lex AS ("+buildFulltextSQL(table, where, pm, args)+")")
	}
	if pm.vector != nil {
		ctes = append(ctes, "vec AS ("+buildVectorSQL(table, where, pm, args)+")")
	}
	var rank string
	switch {
	case pm.vector != nil && pm.textQuery != "":
		ctes = append(ctes, "lexn AS (SELECT id,s/NULLIF(MAX(s) OVER (),0) AS sn FROM lex)")
		rank = "SELECT COALESCE(l.id,v.id) AS id,COALESCE(l.sn,0)*" + args.bind(1-pm.vectorWeight) + "::DOUBLE PRECISION+COALESCE(v.sim,0)*" + args.bind(pm.vectorWeight) + "::DOUBLE PRECISION AS score FROM lexn l FULL OUTER JOIN vec v ON l.id=v.id"
	case pm.vector != nil:
		rank = "SELECT id,sim AS score FROM vec"
	default:
		rank = "SELECT id,s AS score FROM lex"
	}
	ctes = append(ctes, "ranked AS ("+rank+")")
	// An asynchronously refreshed inverted index can still point to a deleted
	// or newly disabled row. Resolve visibility again on current base data.
	return "WITH " + strings.Join(ctes, ",") + " SELECT t.*, r.score+COALESCE(t." + pagerankField + ",0)/100.0 AS _score FROM ranked r JOIN (SELECT * FROM " + table + " WHERE " + where + ") t ON r.id=t.id"
}

func resolveOutputFields(fields []string, metadata bool, pm parsedMatch) string {
	if len(fields) == 0 || slices.Contains(fields, "*") {
		return "*"
	}
	columns := map[string]bool{"id": true, "kb_id": true}
	if !metadata {
		columns["extra"] = true
		if pm.textQuery != "" || pm.vector != nil {
			columns["_score"] = true
			columns[pagerankField] = true
		}
		if pm.vector != nil {
			columns[rawVectorColumn(len(pm.vector))] = true
		}
	}
	for _, field := range fields {
		if _, ok := docMetaDDL[field]; ok || (!metadata && isKnownColumn(field)) {
			columns[field] = true
		}
	}
	var names []string
	for field := range columns {
		names = append(names, field)
	}
	sort.Strings(names)
	return strings.Join(names, ",")
}

func (e *Engine) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	if req == nil || len(req.IndexNames) == 0 || req.Offset < 0 || req.Limit < 0 || req.Offset > math.MaxInt-req.Limit {
		return nil, errors.New("serenedb: invalid request")
	}
	metadata := validMetadataTable(req.IndexNames[0])
	if metadata && len(req.MatchExprs) > 0 {
		return nil, errors.New("serenedb: unsupported metadata match")
	}
	pm, err := parseMatchExprs(req.MatchExprs, max(req.Offset+req.Limit, 1))
	if err != nil {
		return nil, err
	}
	var args arguments
	where, err := searchFilters(&args, req, metadata)
	if err != nil {
		return nil, err
	}
	// Retrieval preserves one index per authorized KB, including repeated
	// owners. A multi-tenant query must not grant every KB to every table.
	grouped := map[string][]string{}
	if slices.ContainsFunc(req.IndexNames[1:], func(name string) bool { return name != req.IndexNames[0] }) {
		owners := map[string]string{}
		if len(req.IndexNames) != len(req.KbIDs) {
			return nil, errors.New("serenedb: ambiguous dataset scope")
		}
		for i, kb := range req.KbIDs {
			table := req.IndexNames[i]
			if owner, ok := owners[kb]; ok && owner != table {
				return nil, errors.New("serenedb: conflicting dataset owners")
			}
			owners[kb] = table
			grouped[table] = append(grouped[table], kb)
		}
	}
	var clauses []string
	if len(req.MatchExprs) > 0 {
		clauses = append(clauses, "_score DESC")
	} else if req.OrderBy != nil {
		for _, order := range req.OrderBy.Fields {
			_, isMeta := docMetaDDL[order.Field]
			if (!metadata && !isKnownColumn(order.Field)) || (metadata && !isMeta) || (order.Type != types.SortAsc && order.Type != types.SortDesc) {
				return nil, errors.New("serenedb: invalid sort")
			}
			suffix := " ASC"
			if order.Type == types.SortDesc {
				suffix = " DESC"
			}
			clauses = append(clauses, order.Field+suffix)
		}
	}
	clauses = append(clauses, "id", "kb_id")
	ordering := strings.Join(clauses, ",")
	var branches []string
	seen := map[string]bool{}
	for _, table := range req.IndexNames {
		if (metadata && !validMetadataTable(table)) || (!metadata && !validChunkTable(table)) {
			return nil, errors.New("serenedb: invalid index")
		}
		if seen[table] {
			continue
		}
		seen[table] = true
		present, err := e.tableExists(ctx, table)
		if err != nil {
			return nil, err
		}
		if !present {
			continue
		}
		scoped := where
		if len(grouped) > 1 {
			ids := make([]string, len(grouped[table]))
			for i, kb := range grouped[table] {
				ids[i] = args.bind(kb)
			}
			scoped += " AND kb_id IN (" + strings.Join(ids, ",") + ")"
		}
		branch := "SELECT * FROM " + table + " WHERE " + scoped
		if len(req.MatchExprs) > 0 {
			branch = buildFusionSQL(table, scoped, pm, &args)
		}
		branches = append(branches, "("+branch+")")
	}
	result := &types.SearchResult{Chunks: []map[string]any{}}
	if len(branches) == 0 {
		return result, nil
	}
	query := strings.Join(branches, " UNION ALL BY NAME ")
	if len(branches) > 1 {
		query = "SELECT * FROM (" + query + ") hits QUALIFY row_number() OVER (PARTITION BY id ORDER BY " + ordering + ")=1"
	}
	if len(req.MatchExprs) == 0 {
		if err := e.db.QueryRowContext(ctx, "SELECT COUNT(*) FROM ("+query+") matches", args...).Scan(&result.Total); err != nil {
			return nil, err
		}
	}
	if req.Limit == 0 {
		return result, nil
	}
	columns := resolveOutputFields(req.SelectFields, metadata, pm)
	query = fmt.Sprintf("SELECT %s FROM (%s) hits ORDER BY %s LIMIT %d OFFSET %d", columns, query, ordering, req.Limit, req.Offset)
	rows, err := e.queryMaps(ctx, query, args...)
	if err != nil {
		return nil, err
	}
	for _, row := range rows {
		result.Chunks = append(result.Chunks, rowToEntity(row))
	}
	if len(req.MatchExprs) > 0 {
		result.Total = int64(len(result.Chunks))
	}
	return result, nil
}

func (e *Engine) GetFields(chunks []map[string]any, fields []string) map[string]map[string]any {
	result := map[string]map[string]any{}
	all := len(fields) == 0 || slices.Contains(fields, "*")
	for _, chunk := range chunks {
		id, _ := chunk["id"].(string)
		if id == "" {
			continue
		}
		row := map[string]any{}
		for key, value := range chunk {
			if all || slices.Contains(fields, key) {
				row[key] = value
			}
		}
		result[id] = row
	}
	return result
}

// GetDocIDs returns logical chunk IDs in result order, preserving duplicates.
func (e *Engine) GetDocIDs(chunks []map[string]interface{}) []string {
	ids := make([]string, 0, len(chunks))
	for _, chunk := range chunks {
		if id := sereneID(chunk); id != "" {
			ids = append(ids, id)
		}
	}
	return ids
}

func (e *Engine) GetAggregation(chunks []map[string]interface{}, field string) []map[string]interface{} {
	counts := map[string]int{}
	add := func(value string) {
		if field == "tag_kwd" {
			value = strings.TrimSpace(value)
		}
		if value != "" {
			counts[value]++
		}
	}
	for _, chunk := range chunks {
		switch value := chunk[field].(type) {
		case string:
			if field != "tag_kwd" {
				add(value)
				continue
			}
			separator := ","
			if field == "tag_kwd" && strings.Contains(value, "###") {
				separator = "###"
			}
			for _, item := range strings.Split(value, separator) {
				add(item)
			}
		case []string:
			for _, item := range value {
				add(item)
			}
		case []interface{}:
			for _, item := range value {
				if text, ok := item.(string); ok {
					add(text)
				}
			}
		}
	}
	keys := make([]string, 0, len(counts))
	for key := range counts {
		keys = append(keys, key)
	}
	sort.Slice(keys, func(i, j int) bool {
		if counts[keys[i]] != counts[keys[j]] {
			return counts[keys[i]] > counts[keys[j]]
		}
		return keys[i] < keys[j]
	})
	result := make([]map[string]interface{}, 0, len(keys))
	for _, key := range keys {
		result = append(result, map[string]interface{}{"key": key, "count": counts[key]})
	}
	return result
}

func sereneID(chunk map[string]any) string { id, _ := chunk["id"].(string); return id }

func (e *Engine) GetHighlight(chunks []map[string]any, keywords []string, field string) map[string]string {
	terms := make([]string, 0, len(keywords))
	for _, key := range keywords {
		if key != "" {
			terms = append(terms, regexp.QuoteMeta(key))
		}
	}
	result := map[string]string{}
	if len(terms) == 0 {
		return result
	}
	sort.SliceStable(terms, func(i, j int) bool { return len(terms[i]) > len(terms[j]) })
	pattern, err := regexp.Compile("(?i)(" + strings.Join(terms, "|") + ")")
	if err != nil {
		return result
	}
	for _, chunk := range chunks {
		text, _ := chunk[field].(string)
		var out strings.Builder
		end := 0
		for _, hit := range pattern.FindAllStringIndex(text, -1) {
			out.WriteString(html.EscapeString(text[end:hit[0]]))
			out.WriteString("<em>" + html.EscapeString(text[hit[0]:hit[1]]) + "</em>")
			end = hit[1]
		}
		if end > 0 {
			out.WriteString(html.EscapeString(text[end:]))
			result[sereneID(chunk)] = out.String()
		}
	}
	return result
}
