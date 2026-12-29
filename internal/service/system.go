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
	"context"
	"errors"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/server"
	"multirag/internal/storage"
	"strings"
	"time"
)

// SystemService system service
type SystemService struct {
	systemSettingsDAO *dao.SystemSettingsDAO
	healthChecks      map[string]func(context.Context) error
}

// NewSystemService create system service
func NewSystemService() *SystemService {
	return &SystemService{systemSettingsDAO: dao.NewSystemSettingsDAO()}
}

// ConfigResponse system configuration response
type ConfigResponse struct {
	RegisterEnabled      int  `json:"registerEnabled"`
	DisablePasswordLogin bool `json:"disablePasswordLogin"`
}

// GetConfig get system configuration
func (s *SystemService) GetConfig() (*ConfigResponse, error) {
	cfg := server.GetConfig()
	return &ConfigResponse{
		RegisterEnabled:      cfg.RegisterEnabled(),
		DisablePasswordLogin: cfg.Authentication().DisablePasswordLogin,
	}, nil
}

// VersionResponse version response
type VersionResponse struct {
	Version string `json:"version"`
	Type    string `json:"type"`
}

// GetVersion get MultiRAG version
func (s *SystemService) GetVersion() (*VersionResponse, error) {
	version := common.GetMultiRAGVersion()
	return &VersionResponse{
		Version: version,
		Type:    common.GetMultiRAGType(),
	}, nil
}

// HealthzMeta includes timing and sanitized dependency failures.
type HealthzMeta struct {
	Elapsed string `json:"elapsed"`
	Reason  string `json:"reason,omitempty"`
	Error   string `json:"error,omitempty"`
}
type HealthzResponse struct {
	DB           string                 `json:"db"`
	Redis        string                 `json:"redis"`
	DocEngine    string                 `json:"doc_engine"`
	MessageQueue string                 `json:"message_queue"`
	Storage      string                 `json:"storage"`
	Status       string                 `json:"status"`
	Meta         map[string]HealthzMeta `json:"_meta,omitempty"`
}

// GetComponentsHealthz runs the same bounded, sanitized probes on both servers.
func GetComponentsHealthz(ctx context.Context) (*HealthzResponse, bool) {
	return (&SystemService{}).Healthz(ctx)
}

func (s *SystemService) Healthz(ctx context.Context) (*HealthzResponse, bool) {
	checks := s.healthChecks
	if checks == nil {
		checks = map[string]func(context.Context) error{
			"db": func(ctx context.Context) error {
				if dao.DB == nil {
					return errHealthUninitialized
				}
				db, err := dao.DB.DB()
				if err != nil {
					return err
				}
				return db.PingContext(ctx)
			},
			"redis": func(ctx context.Context) error {
				if redisengine.Get() == nil {
					return errHealthUninitialized
				}
				return redisengine.Get().PingContext(ctx)
			},
			"doc_engine": func(ctx context.Context) error { return documentEngineHealth(ctx, engine.Get()) },
			"message_queue": func(ctx context.Context) error {
				queue := engine.GetMessageQueueEngine()
				if queue == nil {
					return errHealthUninitialized
				}
				if queue.CheckStatus() != "CONNECTED" {
					return errors.New("message queue disconnected")
				}
				return nil
			},
			"storage": func(ctx context.Context) error {
				if storage.GetStorageFactory().GetStorage() == nil {
					return errHealthUninitialized
				}
				return storage.Readiness(ctx)
			},
		}
	}
	states := map[string]string{}
	meta := map[string]HealthzMeta{}
	allOK := true
	for _, key := range []string{"db", "redis", "doc_engine", "storage", "message_queue"} {
		start := time.Now()
		bounded, cancel := context.WithTimeout(ctx, 3*time.Second)
		check := checks[key]
		var err error
		if check == nil {
			err = errHealthUninitialized
		} else {
			err = check(bounded)
		}
		if bounded.Err() != nil {
			err = bounded.Err()
		}
		cancel()
		states[key] = "ok"
		m := HealthzMeta{Elapsed: fmt.Sprintf("%.1f", float64(time.Since(start).Microseconds())/1000)}
		if err != nil {
			allOK = false
			states[key] = "nok"
			m.Error = key + " health check failed"
			m.Reason = "probe_failed"
			switch {
			case errors.Is(err, context.DeadlineExceeded), errors.Is(err, context.Canceled):
				m.Reason = "timeout"
			case errors.Is(err, errHealthUnsupported):
				m.Reason = "unsupported"
			case errors.Is(err, errHealthUninitialized):
				m.Reason = "uninitialized"
			}
		}
		meta[key] = m
	}
	status := "ok"
	if !allOK {
		status = "nok"
	}
	return &HealthzResponse{DB: states["db"], Redis: states["redis"], DocEngine: states["doc_engine"], Storage: states["storage"], MessageQueue: states["message_queue"], Status: status, Meta: meta}, allOK
}

var errHealthUnsupported = errors.New("active health probe unavailable")
var errHealthUninitialized = errors.New("dependency not initialized")

func documentEngineHealth(ctx context.Context, store engine.DocEngine) error {
	if store == nil {
		return errHealthUninitialized
	}
	if kind, ok := store.(interface{ Type() string }); ok && kind.Type() == "infinity" {
		return errHealthUnsupported
	}
	return store.Ping(ctx)
}

// GetPublicConfigs returns an explicit allowlist; credentials and arbitrary URLs never serialize.
func (s *SystemService) GetPublicConfigs() (map[string]any, error) {
	cfg := server.GetConfig()
	if cfg == nil {
		return nil, errors.New("configuration unavailable")
	}
	return map[string]any{"RegisterEnabled": cfg.RegisterEnabled(), "Language": cfg.Language(), "Log": map[string]any{"Level": common.GetLogLevel()}, "Database": map[string]any{"Driver": cfg.Database().Driver}, "DocEngine": map[string]any{"Type": cfg.DocEngine().Type}, "StorageEngine": map[string]any{"Type": cfg.StorageEngine().Type}}, nil
}

// ListAllVariables list all variables
// Returns all system settings from database
func (s *SystemService) ListAllVariables(ctx context.Context) ([]map[string]interface{}, error) {
	settings, err := s.systemSettingsDAO.GetAll(ctx, dao.DB)
	if err != nil {
		return nil, err
	}

	return common.FormatSystemSettings(settings), nil
}

func (s *SystemService) ShowVariable(ctx context.Context, varName string) ([]map[string]interface{}, error) {
	settings, err := s.systemSettingsDAO.GetByName(ctx, dao.DB, varName)
	if err != nil {
		return nil, err
	}

	if len(settings) == 0 {
		settings, err = s.systemSettingsDAO.GetByNamePrefix(ctx, dao.DB, varName)
		if err != nil {
			return nil, err
		}
		if len(settings) == 0 {
			return nil, fmt.Errorf("can't get setting: %s", varName)
		}
	}
	return common.FormatSystemSettings(settings), nil
}

// SetVariable set variable
// Creates or updates a system setting
// If the setting exists, updates it; otherwise creates a new one
func (s *SystemService) SetVariable(ctx context.Context, varName, varValue string) error {
	if strings.TrimSpace(varName) == "" || len(varName) > 128 {
		return errors.New("invalid variable name")
	}
	settings, err := s.systemSettingsDAO.GetByName(ctx, dao.DB, varName)
	if err != nil {
		return err
	}

	if len(settings) == 1 {
		setting := &settings[0]
		if err = common.ValidateSystemSettingValue(*setting, varValue); err != nil {
			return err
		}
		setting.Value = varValue
		return s.systemSettingsDAO.UpdateByName(ctx, dao.DB, varName, setting)
	} else if len(settings) > 1 {
		return fmt.Errorf("can't update more than 1 setting: %s", varName)
	}

	dataType := common.InferSystemSettingDataType(varName)
	newSetting := &entity.SystemSettings{
		Name:     varName,
		Value:    varValue,
		Source:   "admin",
		DataType: dataType,
	}
	if err = common.ValidateSystemSettingValue(*newSetting, varValue); err != nil {
		return err
	}
	return s.systemSettingsDAO.Create(ctx, dao.DB, newSetting)
}

// Config methods

// ListAllConfigs list all configs
// Returns all service configurations from the config file
func (s *SystemService) ListAllConfigs() ([]map[string]interface{}, error) {
	config, err := s.GetPublicConfigs()
	if err != nil {
		return nil, err
	}
	return []map[string]any{config}, nil
}

// Environment methods

// ListEnvironments list all environments
func (s *SystemService) ListEnvironments() ([]map[string]interface{}, error) {
	result := make([]map[string]interface{}, 0)

	// DOC_ENGINE
	docEngine := common.GetEnv(common.EnvDocEngine)
	if docEngine == "" {
		docEngine = "elasticsearch"
	}
	result = append(result, map[string]interface{}{
		"env":   "DOC_ENGINE",
		"value": docEngine,
	})

	// DEFAULT_SUPERUSER_EMAIL
	defaultSuperuserEmail := common.GetEnvSmall(common.EnvDefaultSuperuserEmail)
	if defaultSuperuserEmail == "" {
		defaultSuperuserEmail = "admin@multirag.com"
	}
	result = append(result, map[string]interface{}{
		"env":   common.EnvDefaultSuperuserEmail,
		"value": defaultSuperuserEmail,
	})

	// DB_TYPE
	dbType := common.GetEnvSmall(common.EnvDBType)
	if dbType == "" {
		dbType = "mysql"
	}
	result = append(result, map[string]interface{}{
		"env":   "DB_TYPE",
		"value": dbType,
	})

	// DEVICE
	device := common.GetEnvSmall(common.EnvDevice)
	if device == "" {
		device = "cpu"
	}
	result = append(result, map[string]interface{}{
		"env":   "DEVICE",
		"value": device,
	})

	// STORAGE_IMPL
	storageImpl := common.GetEnvSmall(common.EnvStorageImpl)
	if storageImpl == "" {
		storageImpl = "MINIO"
	}
	result = append(result, map[string]interface{}{
		"env":   common.EnvStorageImpl,
		"value": storageImpl,
	})

	return result, nil
}
