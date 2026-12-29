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
	"errors"
	"strings"
)

// Reject obsolete envelopes before they can override typed settings.
func ValidateDatasetParserFields(config map[string]any) error {
	if _, legacy := config["ext"]; legacy {
		return errors.New("parser_config.ext is not supported")
	}
	if raptor, ok := config["raptor"].(map[string]any); ok {
		if _, legacy := raptor["ext"]; legacy {
			return errors.New("parser_config.raptor.ext is not supported")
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
