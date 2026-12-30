// Package configtest applies isolated overrides to the active server snapshot.
package configtest

import (
	"testing"

	"multirag/internal/server"
	"multirag/internal/server/config"
)

// Override restores the exact previous snapshot at cleanup. It may also be
// restored early when a test checks both sides of a configuration change.
func Override(t testing.TB, apply func(*config.Settings)) func() {
	t.Helper()
	before := server.GetConfig()
	if before == nil {
		t.Fatal("load a server configuration before overriding it")
	}
	next, err := before.With(apply)
	if err != nil {
		t.Fatal(err)
	}
	if err := server.Activate(next); err != nil {
		t.Fatal(err)
	}
	restored := false
	restore := func() {
		if !restored {
			if err := server.Activate(before); err != nil {
				t.Error(err)
			}
			restored = true
		}
	}
	t.Cleanup(restore)
	return restore
}
