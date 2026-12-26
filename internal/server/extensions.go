package server

import "fmt"

// WithExtensions starts route providers before serving requests. Each provider
// owns its running resources until the server exits or a later provider fails.
func WithExtensions(serve func() error, start ...func() (func(), error)) error {
	for _, register := range start {
		stop, err := register()
		if err != nil {
			return fmt.Errorf("start server extension: %w", err)
		}
		if stop != nil {
			defer stop()
		}
	}
	return serve()
}
