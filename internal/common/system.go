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

package common

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
)

type systemSetting interface {
	SettingFields() (name, dataType, value string)
}

func FormatSystemSetting(setting systemSetting) map[string]interface{} {
	actualName, kind, value := setting.SettingFields()
	name := strings.ToLower(actualName)
	// Sandbox JSON can include private keys and passwords. Its dedicated
	// configuration endpoint is responsible for returning safe fields.
	if strings.HasPrefix(name, "sandbox.") && kind == "json" {
		value = "{}"
	}
	for _, key := range []string{"password", "passwd", "secret", "token", "credential", "api_key", "private_key", "access_key"} {
		if strings.Contains(name, key) {
			value = ""
			break
		}
	}
	return map[string]interface{}{
		"data_type":    kind,
		"name":         actualName,
		"setting_type": "config",
		"value":        value,
	}
}

func FormatSystemSettings[T systemSetting](settings []T) []map[string]interface{} {
	result := make([]map[string]interface{}, 0, len(settings))
	for _, setting := range settings {
		result = append(result, FormatSystemSetting(setting))
	}
	return result
}

func ValidateSystemSettingValue(setting systemSetting, value string) error {
	actualName, kind, _ := setting.SettingFields()
	if strings.HasPrefix(strings.ToLower(actualName), "auth.feishu.") {
		return fmt.Errorf("use the Feishu login settings endpoint")
	}
	dataType := strings.ToLower(kind)
	switch dataType {
	case "string":
		return nil
	case "integer", "int":
		if _, err := strconv.Atoi(value); err != nil {
			return fmt.Errorf("invalid integer value for %s", actualName)
		}
	case "bool", "boolean":
		if value != "true" && value != "false" {
			return fmt.Errorf("invalid bool value for %s: expected true or false", actualName)
		}
	case "json":
		if !json.Valid([]byte(value)) {
			return fmt.Errorf("invalid JSON value for %s", actualName)
		}
	default:
		return fmt.Errorf("unsupported data type for %s: %s", actualName, kind)
	}
	return nil
}

func InferSystemSettingDataType(name string) string {
	if strings.HasPrefix(name, "sandbox.") {
		return "json"
	}
	if strings.HasSuffix(name, ".enabled") {
		return "bool"
	}
	return "string"
}
