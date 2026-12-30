package storage

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/minio/minio-go/v7"

	serverconfig "multirag/internal/server/config"
)

func TestStorageCanceledBeforeOperation(t *testing.T) {
	for _, store := range []Storage{NewMemoryStorage(), &MinioStorage{}, &S3Storage{}, &OSSStorage{}, &GCSStorage{}, ForRuntimeUploads(&OSSStorage{bucket: "shared"})} {
		t.Run(store.Type(), func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			cancel()
			check := func(op string, err error) {
				t.Helper()
				if !errors.Is(err, context.Canceled) {
					t.Fatalf("%s ignored canceled request: %v", op, err)
				}
			}
			if store.Health(ctx) || store.BucketExists(ctx, "tenant") || store.ObjExist(ctx, "tenant", "same") {
				t.Fatal("canceled probe returned true")
			}
			if store.Copy(ctx, "tenant", "same", "other", "same") || store.Move(ctx, "tenant", "same", "other", "same") {
				t.Fatal("canceled transfer returned true")
			}
			exists, err := store.ObjectExists(ctx, "tenant", "same")
			check("object", err)
			bucket, err := store.BucketExistsWithError(ctx, "tenant")
			check("bucket", err)
			if exists || bucket {
				t.Fatal("canceled probe reported an object")
			}
			check("put", store.Put(ctx, "tenant", "same", []byte("test")))
			data, err := store.Get(ctx, "tenant", "same")
			check("get", err)
			names, err := store.ListObjects(ctx, "tenant")
			check("list", err)
			url, err := store.GetPresignedURL(ctx, "tenant", "same", time.Minute)
			check("sign", err)
			if data != nil || names != nil || url != "" {
				t.Fatal("a canceled read produced output")
			}
			check("remove", store.Remove(ctx, "tenant", "same"))
			check("remove empty", store.RemoveEmptyBucket(ctx, "tenant"))
			check("remove bucket", store.RemoveBucket(ctx, "tenant"))
		})
	}
}

func TestStorageBucketRemovalAndMoveRespectOwnership(t *testing.T) {
	ctx := t.Context()
	m := NewMemoryStorage()
	for _, b := range []string{"a", "b"} {
		if err := m.Put(ctx, b, "same", []byte(b)); err != nil {
			t.Fatal(err)
		}
	}
	if err := m.RemoveEmptyBucket(ctx, "a"); err == nil {
		t.Fatal("removed a nonempty bucket")
	}
	if !m.Move(ctx, "a", "same", "a", "same") {
		t.Fatal("self move must preserve an existing object")
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if m.Move(canceled, "a", "same", "b", "same") || m.Copy(canceled, "a", "same", "b", "same") {
		t.Fatal("canceled transfer succeeded")
	}
	for _, b := range []string{"a", "b"} {
		if data, err := m.Get(ctx, b, "same"); string(data) != b || err != nil {
			t.Fatalf("unexpected data for %s: %v %q", b, err, data)
		}
	}
	if !m.Move(ctx, "a", "same", "b", "moved") || m.ObjExist(ctx, "a", "same") {
		t.Fatal("move did not retire source")
	}
	if err := m.RemoveEmptyBucket(ctx, "a"); err != nil || m.BucketExists(ctx, "a") {
		t.Fatal("remove empty", err)
	}
	if !m.ObjExist(ctx, "b", "same") || !m.ObjExist(ctx, "b", "moved") {
		t.Fatal("foreign object removed")
	}
}

type storageAttemptBody struct {
	io.Reader
	readErr, closeErr error
	closes            atomic.Int32
}

func (b *storageAttemptBody) Read(p []byte) (int, error) {
	n, err := b.Reader.Read(p)
	if err == io.EOF && b.readErr != nil {
		return n, b.readErr
	}
	return n, err
}
func (b *storageAttemptBody) Close() error { b.closes.Add(1); return b.closeErr }

func TestStorageReadDoesNotReturnPartialOrUnclosedBytes(t *testing.T) {
	closeErr := errors.New("body close failed")
	for _, readErr := range []error{nil, io.ErrUnexpectedEOF} {
		body := &storageAttemptBody{Reader: strings.NewReader("partial"), readErr: readErr, closeErr: closeErr}
		data, err := readObjectBody(t.Context(), body)
		if data != nil || body.closes.Load() != 1 || !errors.Is(err, closeErr) || readErr != nil && !errors.Is(err, readErr) {
			t.Fatalf("body result %q %v closes %d", data, err, body.closes.Load())
		}
	}
}

func TestStorageReadClosesBeforeRetry(t *testing.T) {
	for _, kind := range []string{"s3", "oss"} {
		t.Run(kind, func(t *testing.T) {
			t.Parallel()
			first := &storageAttemptBody{Reader: strings.NewReader("first"), readErr: io.ErrUnexpectedEOF}
			last := &storageAttemptBody{Reader: strings.NewReader("last")}
			calls := 0
			client := s3.New(s3.Options{Region: "us-east-1", BaseEndpoint: aws.String("http://storage.invalid"), UsePathStyle: true, RetryMaxAttempts: 1, Credentials: credentials.NewStaticCredentialsProvider("owned", "owned", ""), HTTPClient: &http.Client{Transport: objectProbeTransport(func(r *http.Request) (*http.Response, error) {
				calls++
				if r.Method != http.MethodGet {
					t.Fatalf("unexpected method %s", r.Method)
				}
				body := first
				if calls > 1 {
					if first.closes.Load() != 1 {
						t.Fatal("retried before closing first body")
					}
					body = last
				}
				return &http.Response{Request: r, StatusCode: http.StatusOK, Header: make(http.Header), Body: body}, nil
			})}})
			var store Storage = &S3Storage{client: client}
			if kind == "oss" {
				store = &OSSStorage{client: client}
			}
			data, err := store.Get(t.Context(), "tenant", "key")
			if err != nil || string(data) != "last" || calls != 2 || last.closes.Load() != 1 {
				t.Fatalf("read %q err %v calls %d closes %d", data, err, calls, last.closes.Load())
			}
		})
	}
}

func TestStorageRetryStopsAtPermanentErrorAndCancellation(t *testing.T) {
	for _, failure := range []error{ErrNotFound, context.DeadlineExceeded, minio.ErrorResponse{Code: "AccessDenied", StatusCode: 403}} {
		calls := 0
		err := retryStorage(t.Context(), 3, func() error { calls++; return failure })
		if !errors.Is(err, failure) || calls != 1 {
			t.Fatalf("retried permanent error %v %d", err, calls)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	started := make(chan struct{})
	done := make(chan error, 1)
	go func() {
		done <- retryStorage(ctx, 5, func() error { close(started); return io.ErrUnexpectedEOF })
	}()
	<-started
	cancel()
	select {
	case err := <-done:
		if !errors.Is(err, context.Canceled) {
			t.Fatal(err)
		}
	case <-time.After(800 * time.Millisecond):
		t.Fatal("retry interval blocked cancellation")
	}
}

type cancelOnClose struct {
	*trackedStorage
	cancel context.CancelFunc
}

func (s *cancelOnClose) Close() error { s.cancel(); return s.trackedStorage.Close() }
func TestStorageInitDoesNotPublishAfterCanceledRetirement(t *testing.T) {
	isolateStorage(t)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	f := GetStorageFactory()
	prior := &cancelOnClose{trackedStorage: &trackedStorage{Storage: NewMemoryStorage()}, cancel: cancel}
	f.SetStorage(prior)
	cfg := serverconfig.StorageConfig{Type: serverconfig.StorageMinio, Minio: &serverconfig.MinioConfig{Host: "127.0.0.1:1"}}
	if err := Init(ctx, cfg); !errors.Is(err, context.Canceled) || prior.closes.Load() != 1 || f.GetStorage() != nil {
		t.Fatalf("client published after cancellation: %v", err)
	}
	var wg sync.WaitGroup
	for range 8 {
		wg.Go(func() {
			if err := Init(t.Context(), cfg); err != nil {
				t.Error(err)
			}
		})
		wg.Go(func() {
			if err := CloseStorage(); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	if err := Init(t.Context(), cfg); err != nil || f.GetStorage() == nil {
		t.Fatalf("failed to reinitialize: %v", err)
	}
}
