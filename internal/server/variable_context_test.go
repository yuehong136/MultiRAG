package server

import (
	"context"
	"errors"
	"testing"
	"testing/synctest"
	"time"
)

type variableStoreProbe struct {
	read   func(context.Context) (string, error)
	write  func(context.Context, string, time.Duration) bool
	insert func(context.Context, string) (bool, error)
}

func (s variableStoreProbe) Get(ctx context.Context, _ string) (string, error) { return s.read(ctx) }
func (s variableStoreProbe) Set(ctx context.Context, _ string, v string, ttl time.Duration) bool {
	return s.write(ctx, v, ttl)
}
func (s variableStoreProbe) SetNX(ctx context.Context, _ string, v string, _ time.Duration) (bool, error) {
	return s.insert(ctx, v)
}

func withoutFixedSecret(t *testing.T) {
	t.Helper()
	preserveConfig(t)
	if err := Activate(nil); err != nil {
		t.Fatal(err)
	}
	before := globalVariables
	globalVariables = nil
	t.Cleanup(func() { globalVariables = before })
}
func TestVariableInitializationFollowsContext(t *testing.T) {
	withoutFixedSecret(t)
	ctx := t.Context()
	stopped, cancel := context.WithCancel(ctx)
	cancel()
	probe := variableStoreProbe{}
	for _, run := range []func(context.Context, VariableStore) error{InitVariables, RefreshVariables, SaveToStorage} {
		if err := run(stopped, probe); !errors.Is(err, context.Canceled) {
			t.Fatalf("pre-cancelled store call: %v", err)
		}
	}
	failed := errors.New("write failed")
	probe.read = func(context.Context) (string, error) { return "", nil }
	probe.insert = func(context.Context, string) (bool, error) { return false, failed }
	if err := InitVariables(ctx, probe); !errors.Is(err, failed) || GetVariables() != nil {
		t.Fatal("failed insert published a key", err)
	}
	midway, stop := context.WithCancel(ctx)
	probe.insert = func(context.Context, string) (bool, error) { stop(); return true, nil }
	if err := InitVariables(midway, probe); !errors.Is(err, context.Canceled) || GetVariables() != nil {
		t.Fatal("key published after cancellation", err)
	}
	reads := 0
	probe.read = func(in context.Context) (string, error) {
		if in != ctx {
			t.Fatal("wrong read context")
		}
		reads++
		if reads == 1 {
			return "", nil
		}
		return "winner", nil
	}
	probe.insert = func(in context.Context, v string) (bool, error) {
		if in != ctx || v == "" {
			t.Fatal("wrong insert context or empty candidate")
		}
		return false, nil
	}
	if err := InitVariables(ctx, probe); err != nil || reads != 2 || GetSecretKey() != "winner" {
		t.Fatal("did not adopt winning value", err)
	}
	snap := GetVariables()
	snap.SecretKey = "external"
	probe.write = func(in context.Context, v string, ttl time.Duration) bool {
		return in == ctx && v == "winner" && ttl == 0
	}
	if err := SaveToStorage(ctx, probe); err != nil {
		t.Fatal(err)
	}
	probe.read = func(context.Context) (string, error) { return "rotated", nil }
	if err := RefreshVariables(ctx, probe); err != nil || GetSecretKey() != "rotated" {
		t.Fatal(err)
	}
	probe.read = func(context.Context) (string, error) { return "", nil }
	if err := RefreshVariables(ctx, probe); err == nil || GetSecretKey() != "rotated" {
		t.Fatal("lost valid secret on missing read")
	}
}
func TestVariableWatcherCancelsInflightRead(t *testing.T) {
	withoutFixedSecret(t)
	synctest.Test(t, func(t *testing.T) {
		for _, byParent := range []bool{false, true} {
			parent, cancel := context.WithCancel(t.Context())
			entered, exited := make(chan struct{}), make(chan struct{})
			w := NewVariableWatcher(variableStoreProbe{read: func(ctx context.Context) (string, error) {
				close(entered)
				<-ctx.Done()
				close(exited)
				return "late value", nil
			}})
			if w.Start(parent, 0) == nil {
				t.Fatal("accepted invalid interval")
			}
			if err := w.Start(parent, time.Second); err != nil {
				t.Fatal(err)
			}
			if w.Start(parent, time.Second) == nil {
				t.Fatal("duplicate watcher")
			}
			<-entered
			if byParent {
				cancel()
				<-exited
			}
			w.Stop()
			select {
			case <-exited:
			default:
				t.Fatal("Stop returned with pending read")
			}
			cancel()
			w.Stop()
			if GetVariables() != nil || !errors.Is(w.Start(parent, time.Second), context.Canceled) {
				t.Fatal("cancelled refresh published or restarted")
			}
		}
	})
}
