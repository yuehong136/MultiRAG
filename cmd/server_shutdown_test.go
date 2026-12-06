package main

import (
	"context"
	"errors"
	"io"
	"multirag/internal/agent/component"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

type shutdownBrowser struct {
	entered chan struct{}
	stopped chan struct{}
	once    sync.Once
}

func (b *shutdownBrowser) RunExtract(ctx context.Context, _ component.RunExtractRequest) (string, error) {
	close(b.entered)
	select {
	case <-ctx.Done():
		return "", ctx.Err()
	case <-b.stopped:
		return "", context.Canceled
	}
}
func (*shutdownBrowser) RunTask(context.Context, component.RunTaskRequest) (string, error) {
	return "", errors.New("unexpected multi-step task in shutdown test")
}

func (b *shutdownBrowser) Close() error { b.once.Do(func() { close(b.stopped) }); return nil }

func TestShutdownDrainsActiveBrowserHandler(t *testing.T) {
	browser := &shutdownBrowser{entered: make(chan struct{}), stopped: make(chan struct{})}
	previous := component.DefaultRuntime
	component.SetDefaultStagehandInvoker(browser)
	defer component.SetDefaultStagehandInvoker(previous)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := browser.RunExtract(r.Context(), component.RunExtractRequest{}); !errors.Is(err, context.Canceled) {
			t.Errorf("browser ended with %v", err)
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer srv.Close()
	defer browser.Close()
	request := make(chan error, 1)
	go func() {
		res, err := srv.Client().Get(srv.URL)
		if err == nil {
			_, err = io.Copy(io.Discard, res.Body)
			res.Body.Close()
			if res.StatusCode != http.StatusNoContent {
				err = errors.New("handler failed to finish")
			}
		}
		request <- err
	}()
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	select {
	case <-browser.entered:
	case <-ctx.Done():
		t.Fatal("browser handler never started")
	}
	if err := shutdownServer(ctx, srv.Config); err != nil {
		t.Fatal(err)
	}
	if err := <-request; err != nil {
		t.Fatal(err)
	}
	if resp, err := srv.Client().Get(srv.URL); err == nil {
		resp.Body.Close()
		t.Fatal("listener accepted a request after shutdown")
	}
}
