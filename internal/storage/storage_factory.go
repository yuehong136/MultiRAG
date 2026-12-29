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
	"context"
	"errors"
	"fmt"
	"sync"

	serverconfig "multirag/internal/server/config"
)

// Factory owns the active client. Configuration belongs to the startup snapshot.
type Factory struct {
	mu      sync.RWMutex
	storage Storage
}

var globalFactory Factory

func GetStorageFactory() *Factory { return &globalFactory }

// Init constructs the selected backend before retiring a working client.
func Init(ctx context.Context, cfg serverconfig.StorageConfig) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	next, err := newStorage(ctx, cfg)
	if err != nil {
		return fmt.Errorf("initialize %s storage: %w", cfg.Type, err)
	}

	f := GetStorageFactory()
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return errors.Join(err, next.Close())
	}
	if err := f.closeLocked(); err != nil {
		return errors.Join(err, next.Close())
	}
	if err := ctx.Err(); err != nil {
		return errors.Join(err, next.Close())
	}
	f.storage = next
	return nil
}

func newStorage(ctx context.Context, cfg serverconfig.StorageConfig) (Storage, error) {
	switch cfg.Type {
	case serverconfig.StorageMinio:
		if cfg.Minio != nil {
			return NewMinioStorage(*cfg.Minio)
		}
	case serverconfig.StorageS3:
		if cfg.S3 != nil {
			return NewS3Storage(ctx, *cfg.S3)
		}
	case serverconfig.StorageOSS:
		if cfg.OSS != nil {
			return NewOSSStorage(ctx, *cfg.OSS)
		}
	case serverconfig.StorageGCS:
		if cfg.GCS != nil {
			return NewGCSStorage(ctx, *cfg.GCS)
		}
	default:
		return nil, fmt.Errorf("unsupported storage type: %s", cfg.Type)
	}
	return nil, fmt.Errorf("%s configuration missing", cfg.Type)
}

// CloseStorage releases the current client once, including on shutdown retries.
func CloseStorage() error {
	f := GetStorageFactory()
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.closeLocked()
}

func (f *Factory) closeLocked() error {
	if f.storage == nil {
		return nil
	}
	previous := f.storage
	f.storage = nil
	return previous.Close()
}

func (f *Factory) GetStorage() Storage {
	f.mu.RLock()
	defer f.mu.RUnlock()
	return f.storage
}

// SetStorage installs an externally owned client for isolated tests.
func (f *Factory) SetStorage(store Storage) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.storage = store
}
