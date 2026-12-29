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
	"context"
	"fmt"
	"sync"
	"time"

	"go.uber.org/zap"

	"multirag/internal/common"
	"multirag/internal/utility"
)

// Variables holds all runtime variables that can be changed during system operation
// Unlike Config, these can be modified at runtime
type Variables struct {
	SecretKey string `json:"secret_key"`
}

// VariableStore interface for persistent storage (e.g., Redis)
type VariableStore interface {
	Get(ctx context.Context, key string) (string, error)
	Set(ctx context.Context, key string, value string, exp time.Duration) bool
	SetNX(ctx context.Context, key string, value string, exp time.Duration) (bool, error)
}

var (
	globalVariables *Variables
	variablesMu     sync.RWMutex
)

const (
	// SecretKeyRedisKey is the Redis key for storing secret key
	SecretKeyRedisKey = "multirag:system:secret_key"
	// SecretKeyTTL is the TTL for secret key in Redis (0 = no expiration)
	SecretKeyTTL = 0
)

// InitVariables initializes all runtime variables from persistent storage
// This should be called after Config and Cache are initialized
func InitVariables(ctx context.Context, store VariableStore) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if GetSecretKey() != "" {
		return nil
	}
	if cfg := GetConfig(); cfg != nil && len(cfg.Server().SecretKey) >= 32 {
		return publishInitialKey(ctx, cfg.Server().SecretKey)
	}
	generatedKey, err := utility.GenerateSecretKey()
	if err != nil {
		return fmt.Errorf("failed to generate secret key")
	}
	secretKey, err := GetOrCreateKey(ctx, store, SecretKeyRedisKey, generatedKey)
	if err != nil {
		return fmt.Errorf("failed to initialize secret key: %w", err)
	}
	return publishInitialKey(ctx, secretKey)
}

// Never hold the reader lock over a network round trip. Concurrent starters
// resolve the same winner through SetNX, or use the key already published.
func publishInitialKey(ctx context.Context, key string) error {
	variablesMu.Lock()
	defer variablesMu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	if globalVariables == nil || globalVariables.SecretKey == "" {
		globalVariables = &Variables{SecretKey: key}
	}
	return nil
}

// GetVariables returns the global variables instance
func GetVariables() *Variables {
	variablesMu.RLock()
	defer variablesMu.RUnlock()
	if globalVariables == nil {
		return nil
	}
	snapshot := *globalVariables
	return &snapshot
}

// GetSecretKey returns the current secret key
func GetSecretKey() string {
	variablesMu.RLock()
	defer variablesMu.RUnlock()
	if globalVariables == nil {
		return ""
	}
	return globalVariables.SecretKey
}

// SetSecretKey updates the secret key at runtime
func SetSecretKey(key string) {
	variablesMu.Lock()
	defer variablesMu.Unlock()
	if globalVariables != nil {
		globalVariables.SecretKey = key
		common.Info("Secret key updated at runtime")
	}
}

// GetOrCreateKey gets a key from store, or creates it if not exists
// - If key exists in store, returns the stored value
// - If absent, atomically persists the candidate and returns the actual winner
// - Uses SetNX to ensure atomic creation (only one caller succeeds when key doesn't exist)
func GetOrCreateKey(ctx context.Context, store VariableStore, key string, newValue string) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if newValue == "" {
		return "", fmt.Errorf("empty candidate")
	}
	if store == nil {
		err := fmt.Errorf("store is nil")
		common.Warn("VariableStore is nil, cannot get or create key", zap.String("key", key))
		return "", err
	}

	// Try to get existing value
	value, err := store.Get(ctx, key)
	if err != nil {
		common.Warn("Failed to get key from store", zap.String("key", key), zap.Error(err))
		return "", err
	}

	if err := ctx.Err(); err != nil {
		return "", err
	}
	// Key exists, return the value
	if value != "" {
		common.Debug("Key found in store", zap.String("key", key))
		return value, nil
	}

	// Key doesn't exist, generate new value
	common.Info("Generating new value for key", zap.String("key", key))

	// Try to set with NX (only if not exists) - ensures atomicity
	created, err := store.SetNX(ctx, key, newValue, SecretKeyTTL)
	if err != nil {
		return "", fmt.Errorf("cannot initialize shared secret: %w", err)
	}
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if created {
		common.Warn("SECURITY WARNING: Using auto-generated SECRET_KEY.")
		return newValue, nil
	}

	// Another process might have set it, try to get again
	value, err = store.Get(ctx, key)
	if err != nil {
		common.Warn("Failed to get key after SetNX", zap.String("key", key), zap.Error(err))
		return "", fmt.Errorf("failed to read shared secret after creation race: %w", err)
	}

	if err := ctx.Err(); err != nil {
		return "", err
	}
	if value != "" {
		common.Info("Using value set by another process", zap.String("key", key))
		return value, nil
	}

	// A losing candidate is never a shared signing key.
	return "", fmt.Errorf("shared secret missing after creation race")
}

// RefreshVariables refreshes all variables from storage
// Call this when you want to reload variables from persistent storage
func RefreshVariables(ctx context.Context, store VariableStore) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if cfg := GetConfig(); cfg != nil && len(cfg.Server().SecretKey) >= 32 {
		return nil
	}
	if store == nil {
		return fmt.Errorf("store is nil")
	}
	secretKey, err := store.Get(ctx, SecretKeyRedisKey)
	if err != nil {
		return err
	}
	if secretKey == "" {
		return fmt.Errorf("shared secret missing")
	}
	variablesMu.Lock()
	defer variablesMu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	if cfg := GetConfig(); cfg != nil && len(cfg.Server().SecretKey) >= 32 {
		return nil
	}
	globalVariables = &Variables{SecretKey: secretKey}
	return nil
}

// VariableWatcher cancels an in-flight refresh before waiting for shutdown.
type VariableWatcher struct {
	store  VariableStore
	mu     sync.Mutex
	cancel context.CancelFunc
	done   chan struct{}
}

func NewVariableWatcher(store VariableStore) *VariableWatcher {
	return &VariableWatcher{store: store}
}

func (w *VariableWatcher) Start(parent context.Context, interval time.Duration) error {
	if err := parent.Err(); err != nil {
		return err
	}
	if interval <= 0 {
		return fmt.Errorf("refresh interval must be positive")
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.cancel != nil {
		return fmt.Errorf("variable watcher is already running")
	}
	ctx, cancel := context.WithCancel(parent)
	done := make(chan struct{})
	w.cancel, w.done = cancel, done
	go func() {
		defer close(done)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if err := RefreshVariables(ctx, w.store); err != nil && ctx.Err() == nil {
					common.Warn("Variable refresh failed", zap.Error(err))
				}
			}
		}
	}()
	return nil
}

func (w *VariableWatcher) Stop() {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.cancel != nil {
		w.cancel()
		<-w.done
		w.cancel, w.done = nil, nil
	}
}

func SaveToStorage(ctx context.Context, store VariableStore) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if store == nil {
		return fmt.Errorf("store is nil")
	}
	secret := GetSecretKey()
	if secret == "" {
		return fmt.Errorf("variables not initialized")
	}
	if !store.Set(ctx, SecretKeyRedisKey, secret, SecretKeyTTL) {
		if err := ctx.Err(); err != nil {
			return err
		}
		return fmt.Errorf("failed to save secret key to store")
	}
	return nil
}
