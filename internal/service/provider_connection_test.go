package service

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/entity/models"
)

func TestProviderConnectionProbeCancellation(t *testing.T) {
	for _, mode := range []string{"timeout", "cancel"} {
		t.Run(mode, func(t *testing.T) {
			received, closed := make(chan struct{}), make(chan struct{})
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				close(received)
				select {
				case <-r.Context().Done():
				case <-time.After(3 * time.Second):
					t.Error("request was not cancelled")
				}
				close(closed)
			}))
			defer server.Close()
			timeout, want := time.Second, context.Canceled
			if mode == "timeout" {
				timeout, want = 200*time.Millisecond, context.DeadlineExceeded
			}
			ctx, cancel := context.WithTimeout(context.Background(), timeout)
			defer cancel()
			if mode == "cancel" {
				go func() {
					select {
					case <-received:
						cancel()
					case <-ctx.Done():
					}
				}()
			}
			code, err := probeProviderConnection(ctx, &models.APIConfig{}, func(probe context.Context, config *models.APIConfig) error {
				if probe != config.Context {
					t.Fatal("connection probe lost its deadline scope")
				}
				req, err := http.NewRequestWithContext(probe, http.MethodGet, server.URL, nil)
				if err != nil {
					return err
				}
				resp, err := server.Client().Do(req)
				if resp != nil {
					resp.Body.Close()
				}
				if err != nil {
					return fmt.Errorf("sensitive %w", err)
				}
				return nil
			})
			if code == common.CodeSuccess || !errors.Is(err, want) || strings.Contains(err.Error(), "sensitive") {
				t.Fatalf("unexpected outcome: %v %v", code, err)
			}
			select {
			case <-closed:
			case <-time.After(time.Second):
				t.Fatal("outstanding connection")
			}
		})
	}
}
func TestProviderConnectionProbeResults(t *testing.T) {
	for _, tc := range []struct {
		issue error
		want  string
	}{
		{nil, ""}, {fmt.Errorf("private %w", models.ErrUnsupportedCapability), "unsupported"}, {errors.New("private"), "connection failed"}, {context.DeadlineExceeded, "timed out"},
	} {
		config := &models.APIConfig{}
		code, err := probeProviderConnection(context.Background(), config, func(probe context.Context, in *models.APIConfig) error {
			if probe != in.Context {
				t.Fatal("unexpected probe context")
			}
			deadline, ok := in.Context.Deadline()
			if !ok || time.Until(deadline) > 30*time.Second {
				t.Fatal("missing deadline")
			}
			return tc.issue
		})
		if config.Context.Err() == nil {
			t.Fatal("probe context not released")
		}
		if tc.issue == nil {
			if err != nil || code != common.CodeSuccess {
				t.Fatal("verification failed")
			}
		} else if code == common.CodeSuccess || err == nil || !strings.Contains(err.Error(), tc.want) || strings.Contains(err.Error(), "private") {
			t.Fatalf("unexpected verification failure %v", err)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, err := probeProviderConnection(ctx, &models.APIConfig{}, func(context.Context, *models.APIConfig) error { t.Fatal("cancelled request ran"); return nil })
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("got %v", err)
	}
}
