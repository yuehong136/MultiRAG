package utility

import (
	"errors"

	"multirag/internal/common"
)

// BestEffort reports a soft-state or cleanup failure. Durable task writes
// must return errors to their transaction and must never use this helper.
func BestEffort(label string, action func() error) {
	if action == nil {
		common.Error(label, errors.New("missing best-effort action"))
		return
	}
	if err := action(); err != nil {
		common.Error(label, err)
	}
}
