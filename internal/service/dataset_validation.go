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

package service

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
)

func ValidateParserExtension(ext map[string]any, mode *int) error {
	if _, retired := ext["chunk_method"]; retired {
		return errors.New("Use parser_id for builtin parsers")
	}
	if mode == nil {
		for _, key := range []string{"parser_id", "pipeline_id", "parse_type"} {
			if _, present := ext[key]; present {
				return errors.New("parse_type is required when selecting a parser")
			}
		}
	}
	if v, present := ext["parser_id"]; present {
		id, ok := v.(string)
		if !ok {
			return errors.New("parser_id must be a string")
		}
		if mode == nil || *mode != 2 {
			return ValidateParserID(strings.TrimSpace(id))
		}
	}
	return nil
}

func DatasetUpdateParserID(req UpdateDatasetRequest) (string, bool, error) {
	if req.ParserID == nil {
		return "", false, nil
	}
	parserID := strings.TrimSpace(*req.ParserID)
	if err := ValidateParserID(parserID); err != nil {
		return "", true, err
	}
	return parserID, true, nil
}

// NormalizeDatasetUpdateExt applies supported extension fields through the same validation as the public fields.
func NormalizeDatasetUpdateExt(req UpdateDatasetRequest) (UpdateDatasetRequest, error) {
	if len(req.Ext) == 0 {
		return req, nil
	}
	if err := ValidateParserExtension(req.Ext, req.ParseType); err != nil {
		return req, err
	}
	fields := map[string]any{}
	for key, v := range req.Ext {
		switch key {
		case "name", "description", "avatar", "language", "permission", "parser_config", "pipeline_id", "pagerank", "similarity_threshold", "vector_similarity_weight":
			fields[key] = v
		case "embd_id", "embedding_model":
			if req.EmbdID == nil && req.EmbeddingModel == nil {
				fields[key] = v
			}
		case "parser_id":
			if req.ParserID == nil {
				fields[key] = v
			}
		case "connectors", "auto_metadata_config", "ext", "parse_type":
			continue
		default:
			return req, fmt.Errorf("unsupported dataset extension field %q", key)
		}
	}
	req.Ext = nil
	raw, err := json.Marshal(req)
	if err != nil {
		return req, err
	}
	if err = json.Unmarshal(raw, &fields); err != nil {
		return req, err
	}
	// omitempty drops both {} and null during the merge above. An explicit
	// top-level parser_config must win over the extension even in that case.
	if req.ParserConfigProvided || req.ParserConfig != nil {
		fields["parser_config"] = req.ParserConfig
	}
	raw, err = json.Marshal(fields)
	if err != nil {
		return req, err
	}
	var merged UpdateDatasetRequest
	_, merged.ParserConfigProvided = fields["parser_config"]
	err = json.Unmarshal(raw, &merged)
	return merged, err
}
