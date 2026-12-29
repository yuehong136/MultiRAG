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
	"encoding/json"
	"errors"
	"fmt"
	"github.com/lib/pq"
	"maps"
	"math"
	"multirag/internal/engine/types"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

func isArrayColumn(name string) bool {
	_, ok := arraySet[name]
	return ok
}

func isJSONColumn(name string) bool {
	_, ok := jsonSet[name]
	return ok
}

// decodeValue preserves literal text while decoding known JSON and array
// columns. lib/pq returns arrays as text in PostgreSQL wire format.
func decodeValue(column string, raw any) (any, error) {
	var s string
	switch v := raw.(type) {
	case []byte:
		s = string(v)
	case string:
		s = v
	default:
		return raw, nil
	}
	switch {
	case isJSONColumn(column):
		var v any
		if json.Unmarshal([]byte(s), &v) != nil {
			return nil, errors.New("serenedb: invalid JSON column")
		}
		return v, nil
	case isArrayColumn(column):
		var arr []string
		if pq.Array(&arr).Scan(s) != nil {
			return nil, errors.New("serenedb: invalid string array")
		}
		return arr, nil
	case vectorColumnPattern.MatchString(column) || vectorColumnPattern.MatchString(strings.TrimSuffix(column, "_n")):
		var arr []float64
		if pq.Array(&arr).Scan(s) != nil {
			return nil, errors.New("serenedb: invalid vector")
		}
		return arr, nil
	}
	return s, nil
}

var esBoostRe = regexp.MustCompile(`\^[0-9.]+`)
var esSyntaxRe = regexp.MustCompile(`["()~*?:+\-]|\bAND\b|\bOR\b|\bNOT\b`)

func stripESQuery(matchingText string) string {
	txt := esBoostRe.ReplaceAllString(matchingText, " ")
	txt = esSyntaxRe.ReplaceAllString(txt, " ")
	seen := map[string]struct{}{}
	var out []string
	for t := range strings.FieldsSeq(txt) {
		if _, ok := seen[t]; ok {
			continue
		}
		seen[t] = struct{}{}
		out = append(out, t)
	}
	return strings.Join(out, " ")
}

// l2Normalize returns the unit vector; ip on the unit column is exact cosine.
func l2Normalize(vec []float64) []float64 {
	var s float64
	for _, v := range vec {
		s += v * v
	}
	s = math.Sqrt(s)
	if s == 0 {
		return vec
	}
	out := make([]float64, len(vec))
	for i, v := range vec {
		out[i] = v / s
	}
	return out
}

// vectorLiteral renders a normalized query vector as a typed SQL array literal.
func vectorLiteral(vec []float64) string {
	norm := l2Normalize(vec)
	parts := make([]string, len(norm))
	for i, v := range norm {
		parts[i] = strconv.FormatFloat(v, 'f', -1, 64)
	}
	return fmt.Sprintf("ARRAY[%s]::FLOAT[%d]", strings.Join(parts, ","), len(norm))
}

// Bind all caller values. Only schema columns and checked table names are
// interpolated. A missing scope must never turn a mutation into a full scan.
type arguments []any

func (a *arguments) bind(value any) string {
	*a = append(*a, value)
	return "$" + strconv.Itoa(len(*a))
}

func validChunkTable(name string) bool {
	return validIdentifier(indexRelation(name)) && strings.HasPrefix(name, "multirag_") && len(name) > len("multirag_") && !strings.HasPrefix(name, docMetaPrefix) && name == strings.ToLower(name)
}

func validMetadataTable(name string) bool {
	return validIdentifier(name) && strings.HasPrefix(name, docMetaPrefix) && len(name) > len(docMetaPrefix) && name == strings.ToLower(name)
}

func validVector(v []float64, dim int) bool {
	if dim < 1 || dim > 65535 || len(v) != dim {
		return false
	}
	for _, x := range v {
		if math.IsNaN(x) || math.Abs(x) > math.MaxFloat32 {
			return false
		}
	}
	return true
}

func buildFilters(args *arguments, condition map[string]any, kbIDs []string, metadata, includeUnavailable bool) (string, error) {
	if len(kbIDs) == 0 {
		return "", errors.New("serenedb: missing dataset scope")
	}
	var filters []string
	var scope []string
	for _, id := range kbIDs {
		if strings.TrimSpace(id) == "" {
			return "", errors.New("serenedb: blank dataset scope")
		}
		scope = append(scope, args.bind(id))
	}
	filters = append(filters, "kb_id IN ("+strings.Join(scope, ",")+")")
	if !metadata && !includeUnavailable {
		filters = append(filters, "(available_int IS NULL OR available_int >= 1)")
	}
	valid := func(name string) bool {
		if metadata {
			_, ok := docMetaDDL[name]
			return ok
		}
		return isKnownColumn(name)
	}
	for _, field := range slices.Sorted(maps.Keys(condition)) {
		value := condition[field]
		if field == "must_not" || field == "exists" {
			suffix := " IS NOT NULL"
			if field == "must_not" {
				obj, ok := value.(map[string]any)
				if !ok || len(obj) != 1 {
					return "", errors.New("serenedb: invalid negative filter")
				}
				value = obj["exists"]
				suffix = " IS NULL"
			}
			name, ok := value.(string)
			if !ok || !valid(name) {
				return "", errors.New("serenedb: invalid existence field")
			}
			filters = append(filters, name+suffix)
			continue
		}
		if !valid(field) {
			return "", fmt.Errorf("serenedb: unknown filter %q", field)
		}
		values, _, err := types.ConditionValues(value)
		if err != nil {
			return "", err
		}
		var terms []string
		for _, v := range values {
			switch field {
			case "id", "kb_id", "doc_id":
				if _, ok := v.(string); !ok {
					return "", errors.New("serenedb: invalid scoped identifier")
				}
			}
			ph := args.bind(v)
			if isArrayColumn(field) {
				ph = "list_contains(" + field + "," + ph + ")"
			}
			terms = append(terms, ph)
		}
		if isArrayColumn(field) {
			filters = append(filters, "("+strings.Join(terms, " OR ")+")")
		} else {
			key := field
			if key == "available_int" {
				key = "COALESCE(available_int,1)"
			}
			filters = append(filters, key+" IN ("+strings.Join(terms, ",")+")")
		}
	}
	return strings.Join(filters, " AND "), nil
}

// The extra object carries non-schema fields. It may never override the
// identity, visibility, or typed fields read from the base table.
func rowToEntity(row map[string]any) map[string]any {
	if extra, ok := row["extra"].(map[string]any); ok {
		for field, value := range extra {
			if !isKnownColumn(field) && !strings.HasPrefix(field, "_") && !strings.HasSuffix(field, "_vec_n") {
				row[field] = value
			}
		}
	}
	delete(row, "extra")
	for field := range row {
		if strings.HasSuffix(field, "_vec_n") {
			delete(row, field)
		}
	}
	return row
}
