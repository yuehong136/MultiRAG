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

package server

import (
	"fmt"
	"sync/atomic"
	"time"

	"go.uber.org/zap"
	"multirag/internal/common"
	"multirag/internal/server/config"
)

const DefaultConnectTimeout = 5 * time.Second

var current atomic.Pointer[config.Snapshot]

// Init publishes the resolved configuration only after file, environment and
// command-line options have all passed validation.
func Init(path string, overrides ...func(*config.Settings)) error {
	snapshot, err := config.Load(path)
	if err != nil {
		return err
	}
	for _, override := range overrides {
		snapshot, err = snapshot.With(override)
		if err != nil {
			return err
		}
	}
	return Activate(snapshot)
}

// Activate publishes a complete snapshot. Passing nil clears the active
// configuration during shutdown or test cleanup.
func Activate(snapshot *config.Snapshot) error {
	if snapshot == nil {
		current.Store(nil)
		return nil
	}
	if !snapshot.Loaded() {
		return fmt.Errorf("cannot activate unloaded configuration")
	}
	next := *snapshot
	current.Store(&next)
	return nil
}

// GetConfig returns a stable view that remains valid across reloads.
func GetConfig() *config.Snapshot {
	cfg := current.Load()
	if cfg == nil {
		return nil
	}
	view := *cfg
	return &view
}

func GetAllConfigs() ([]map[string]any, error) {
	return GetConfig().Services()
}

func PrintAll() {
	cfg := GetConfig()
	if cfg == nil {
		common.Info("Configuration not initialized")
		return
	}
	common.Info("Configuration loaded", zap.Strings("sections", cfg.Sections()), zap.String("level", common.GetLogLevel()))
}
