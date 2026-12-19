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

package runtime

import (
	"encoding/json"
	"reflect"
	"strings"
)

// SafeJSONMarshal preserves encoding/json behavior on normal values. If a
// transient callback or channel leaks into workflow data, encode that leaf as
// null without mutating the live state or masking other serialization errors.
func SafeJSONMarshal(value any) ([]byte, error) {
	return marshalStateValue(value, 0)
}

func marshalStateValue(value any, depth int) (json.RawMessage, error) {
	data, err := json.Marshal(value)
	unsupported, ok := err.(*json.UnsupportedTypeError)
	if !ok || depth >= 64 || (unsupported.Type.Kind() != reflect.Func && unsupported.Type.Kind() != reflect.Chan) {
		return data, err
	}
	v := reflect.ValueOf(value)
	switch v.Kind() {
	case reflect.Func, reflect.Chan:
		return json.RawMessage("null"), nil
	case reflect.Pointer:
		return marshalStateValue(v.Elem().Interface(), depth+1)
	case reflect.Slice, reflect.Array:
		items := make([]json.RawMessage, v.Len())
		for i := range items {
			child, childErr := marshalStateValue(v.Index(i).Interface(), depth+1)
			if childErr != nil {
				return nil, childErr
			}
			items[i] = child
		}
		return json.Marshal(items)
	case reflect.Map:
		if v.Type().Key().Kind() != reflect.String {
			return nil, err
		}
		fields := make(map[string]json.RawMessage, v.Len())
		for iter := v.MapRange(); iter.Next(); {
			child, childErr := marshalStateValue(iter.Value().Interface(), depth+1)
			if childErr != nil {
				return nil, childErr
			}
			fields[iter.Key().String()] = child
		}
		return json.Marshal(fields)
	case reflect.Struct:
		// The checkpoint and event envelopes use explicit JSON names. Keep
		// embedded fields and custom encodings under encoding/json's control.
		fields := make(map[string]json.RawMessage, v.NumField())
		for i := 0; i < v.NumField(); i++ {
			field := v.Type().Field(i)
			if !field.IsExported() {
				continue
			}
			tag := field.Tag.Get("json")
			if tag == "-" {
				continue
			}
			name, options, _ := strings.Cut(tag, ",")
			if field.Anonymous || strings.Contains(options, "string") {
				return nil, err
			}
			if name == "" {
				name = field.Name
			}
			item := v.Field(i)
			if strings.Contains(options, "omitempty") && emptyStateField(item) {
				continue
			}
			child, childErr := marshalStateValue(item.Interface(), depth+1)
			if childErr != nil {
				return nil, childErr
			}
			fields[name] = child
		}
		return json.Marshal(fields)
	}
	return nil, err
}

func emptyStateField(v reflect.Value) bool {
	switch v.Kind() {
	case reflect.Array, reflect.Map, reflect.Slice, reflect.String:
		return v.Len() == 0
	case reflect.Struct:
		return false
	}
	return v.IsZero()
}
