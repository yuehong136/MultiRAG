package common

import (
	"context"
	"fmt"
	"time"
)

const (
	DefaultRetryMax   = 3
	DefaultRetryDelay = 2 * time.Second
)

// RetryWithBackoff makes one attempt plus at most retries further attempts.
// A rejected error stops the loop immediately. The delay caps at one minute.
func RetryWithBackoff(ctx context.Context, retries int, delay time.Duration, fn func() error, shouldRetry ...func(error) bool) error {
	delay = min(max(delay, 0), time.Minute)
	for attempt := 0; ; attempt++ {
		if err := ctx.Err(); err != nil {
			return err
		}
		err := fn()
		if err == nil {
			return nil
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if retries <= 0 || (len(shouldRetry) > 0 && shouldRetry[0] != nil && !shouldRetry[0](err)) {
			return err
		}
		if attempt >= retries {
			return fmt.Errorf("failed after %d retries: %w", attempt, err)
		}
		if delay > 0 {
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(delay):
			}
			delay = min(delay*2, time.Minute)
		}
	}
}
