package models

import (
	"context"
	"time"
)

const (
	nonStreamCallTimeout = 2 * time.Minute
	streamCallTimeout    = 10 * time.Minute
	longOpCallTimeout    = 10 * time.Minute
)

// modelOperationConfig copies request settings and preserves parent cancellation.
// The operation owns cancel until all response bodies and sender calls complete.
func modelOperationConfig(parent context.Context, api *APIConfig, timeout time.Duration) (*APIConfig, context.CancelFunc) {
	local := APIConfig{}
	if api != nil {
		local = *api
	}
	ctx, cancel := context.WithTimeout(parent, timeout)
	local.Context = ctx
	return &local, cancel
}

func modelCallConfig(ctx context.Context, api *APIConfig) (*APIConfig, context.CancelFunc) {
	return modelOperationConfig(ctx, api, nonStreamCallTimeout)
}
func modelStreamConfig(ctx context.Context, api *APIConfig) (*APIConfig, context.CancelFunc) {
	return modelOperationConfig(ctx, api, streamCallTimeout)
}
func modelLongOpConfig(ctx context.Context, api *APIConfig) (*APIConfig, context.CancelFunc) {
	return modelOperationConfig(ctx, api, longOpCallTimeout)
}
