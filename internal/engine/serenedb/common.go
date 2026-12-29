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
	"github.com/lib/pq"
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
