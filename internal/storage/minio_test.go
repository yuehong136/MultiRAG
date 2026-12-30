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

package storage

import (
	"encoding/json"
	"fmt"
	"os"
	"testing"

	"multirag/internal/common"
	serverconfig "multirag/internal/server/config"
)

// Test credentials are explicit and separate from the application's storage.
// Keep this file outside Git and restrict its permissions to the current user.
func getMinioConfig() (serverconfig.MinioConfig, error) {
	path := common.GetEnv(common.EnvMultiRAGGoTestMinioConfig)
	if path == "" {
		return serverconfig.MinioConfig{}, fmt.Errorf("set MULTIRAG_GO_TEST_MINIO_CONFIG to a private JSON test configuration")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return serverconfig.MinioConfig{}, fmt.Errorf("read MinIO test config: %w", err)
	}
	var config serverconfig.MinioConfig
	if err := json.Unmarshal(data, &config); err != nil {
		return serverconfig.MinioConfig{}, fmt.Errorf("decode MinIO test config: %w", err)
	}
	if config.Host == "" || config.User == "" || config.Password == "" {
		return serverconfig.MinioConfig{}, fmt.Errorf("MinIO test config requires Host, User and Password")
	}
	if config.Bucket != "" || config.PrefixPath != "" {
		return serverconfig.MinioConfig{}, fmt.Errorf("MinIO test config must not bind a shared bucket or prefix")
	}
	return config, nil
}

func TestNewMinioStorage_InvalidConfig(t *testing.T) {
	// Test with invalid host
	config := serverconfig.MinioConfig{
		Host:     "https://invalid-host.invalid/path",
		User:     "test",
		Password: "test",
		Secure:   false,
	}

	_, err := NewMinioStorage(config)
	if err == nil {
		t.Fatal("MinIO endpoint must be a host without a URL path")
	}
}

func TestMinioTestConfigIsolation(t *testing.T) {
	config := serverconfig.MinioConfig{Host: "localhost:9000", User: "test-user", Password: "test-password"}
	for _, field := range []string{"Bucket", "PrefixPath"} {
		t.Run(field, func(t *testing.T) {
			invalid := config
			if field == "Bucket" {
				invalid.Bucket = "business-data"
			} else {
				invalid.PrefixPath = "shared"
			}
			data, err := json.Marshal(invalid)
			if err != nil {
				t.Fatal(err)
			}
			path := t.TempDir() + "/minio.json"
			if err := os.WriteFile(path, data, 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("MULTIRAG_GO_TEST_MINIO_CONFIG", path)
			if _, err := getMinioConfig(); err == nil {
				t.Fatal("test config accepted shared storage binding")
			}
		})
	}
	t.Run("missing config", func(t *testing.T) {
		t.Setenv("MULTIRAG_GO_TEST_MINIO_CONFIG", "")
		if _, err := getMinioConfig(); err == nil {
			t.Fatal("test config fell back to application credentials")
		}
	})
}
