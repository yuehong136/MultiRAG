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

	serverconfig "multirag/internal/server/config"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
)

func isolateStorage(t *testing.T) {
	t.Helper()
	factory := GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(nil)
	t.Cleanup(func() {
		if err := CloseStorage(); err != nil {
			t.Error(err)
		}
		factory.SetStorage(previous)
	})
}

type trackedStorage struct {
	Storage
	closes atomic.Int32
	err    error
}

func (s *trackedStorage) Close() error {
	s.closes.Add(1)
	return s.err
}

func TestStorageInitOnlyReplacesAfterSuccessfulConstruction(t *testing.T) {
	isolateStorage(t)
	current := &trackedStorage{Storage: NewMemoryStorage()}
	factory := GetStorageFactory()
	factory.SetStorage(current)
	for _, kind := range []serverconfig.StorageType{serverconfig.StorageMinio, serverconfig.StorageS3, serverconfig.StorageOSS, serverconfig.StorageGCS, "unknown"} {
		if err := Init(t.Context(), serverconfig.StorageConfig{Type: kind}); err == nil {
			t.Errorf("accepted missing or unknown storage section %s", kind)
		}
	}
	if err := Init(t.Context(), serverconfig.StorageConfig{Type: serverconfig.StorageGCS, GCS: &serverconfig.GCSConfig{Bucket: "bad/bucket"}}); err == nil {
		t.Fatal("invalid GCS configuration accepted")
	}
	minio := serverconfig.MinioConfig{Host: "127.0.0.1:1", Bucket: "owned", PrefixPath: "stage"}
	cfg := serverconfig.StorageConfig{Type: serverconfig.StorageMinio, Minio: &minio}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := Init(ctx, cfg); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled initialization returned %v", err)
	}
	if factory.GetStorage() != current || current.closes.Load() != 0 {
		t.Fatal("failed initialization retired the active client")
	}
	if err := Init(t.Context(), cfg); err != nil {
		t.Fatal(err)
	}
	minio.Bucket = "changed"
	store, ok := factory.GetStorage().(*MinioStorage)
	if !ok || store.config.Bucket != "owned" || store.bucket != "owned" || current.closes.Load() != 1 {
		t.Fatal("successful initialization must snapshot configuration and retire the previous client once")
	}
}

func TestCloudStorageConstructorCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := NewGCSStorage(ctx, serverconfig.GCSConfig{Bucket: "owned"}); !errors.Is(err, context.Canceled) {
		t.Errorf("GCS: %v", err)
	}
	if _, err := NewS3Storage(ctx, serverconfig.S3Config{}); !errors.Is(err, context.Canceled) {
		t.Errorf("S3: %v", err)
	}
	if _, err := NewOSSStorage(ctx, serverconfig.OSSConfig{}); !errors.Is(err, context.Canceled) {
		t.Errorf("OSS: %v", err)
	}
}

func TestStorageConcurrentCloseAndReplacementError(t *testing.T) {
	isolateStorage(t)
	factory := GetStorageFactory()
	errClose := errors.New("close failed")
	failing := &trackedStorage{Storage: NewMemoryStorage(), err: errClose}
	factory.SetStorage(failing)
	cfg := serverconfig.StorageConfig{Type: serverconfig.StorageMinio, Minio: &serverconfig.MinioConfig{Host: "127.0.0.1:1"}}
	if err := Init(t.Context(), cfg); !errors.Is(err, errClose) || failing.closes.Load() != 1 || factory.GetStorage() != nil {
		t.Fatalf("failed close during replacement: %v", err)
	}
	current := &trackedStorage{Storage: NewMemoryStorage(), err: errClose}
	factory.SetStorage(current)
	var wg sync.WaitGroup
	var reports atomic.Int32
	for range 12 {
		wg.Go(func() {
			if err := CloseStorage(); err != nil {
				if !errors.Is(err, errClose) {
					t.Errorf("close: %v", err)
				}
				reports.Add(1)
			}
		})
	}
	wg.Wait()
	if current.closes.Load() != 1 || reports.Load() != 1 || factory.GetStorage() != nil {
		t.Fatal("concurrent shutdown must close and report exactly once")
	}
}

func TestStorageS3CreateBucketRegion(t *testing.T) {
	for _, region := range []string{"us-east-1", "auto", "eu-central-1"} {
		t.Run(region, func(t *testing.T) {
			calls := 0
			transport := objectProbeTransport(func(r *http.Request) (*http.Response, error) {
				calls++
				if r.Method != http.MethodPut || strings.TrimSuffix(r.URL.Path, "/") != "/owned" {
					t.Errorf("unexpected bucket request %s %s", r.Method, r.URL.Path)
				}
				var body []byte
				if r.Body != nil {
					var err error
					body, err = io.ReadAll(r.Body)
					if err != nil {
						return nil, err
					}
				}
				if region == "eu-central-1" {
					if !strings.Contains(string(body), "<LocationConstraint>"+region+"</LocationConstraint>") {
						t.Errorf("missing region in %s", body)
					}
				} else if len(body) != 0 {
					t.Errorf("unexpected bucket location: %s", body)
				}
				return &http.Response{StatusCode: http.StatusOK, Status: "200 OK", Header: make(http.Header), Body: http.NoBody, Request: r}, nil
			})
			store := &S3Storage{client: s3.New(s3.Options{
				Region: region, BaseEndpoint: aws.String("http://storage.invalid"), UsePathStyle: true,
				Credentials:      credentials.NewStaticCredentialsProvider("owned", "owned", ""),
				RetryMaxAttempts: 1, HTTPClient: &http.Client{Transport: transport},
			})}
			if err := store.createBucket(t.Context(), "owned"); err != nil || calls != 1 {
				t.Fatalf("create bucket: %d calls, %v", calls, err)
			}
		})
	}
}
