package storage

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"

	serverconfig "multirag/internal/server/config"
)

func TestRuntimeUploadAdapterRetainsActorForEntireObjectLifecycle(t *testing.T) {
	for _, kind := range []string{"s3", "oss"} {
		for _, prefix := range []string{"", "prefix"} {
			t.Run(kind+"/"+prefix, func(t *testing.T) {
				objects := map[string]bool{}
				calls := map[string]int{}
				requestCount := 0
				const content = "runtime"
				transport := objectProbeTransport(func(request *http.Request) (*http.Response, error) {
					requestCount++
					path := request.URL.Path
					calls[request.Method+" "+path]++
					status, body := http.StatusOK, ""
					if path == "/physical" && request.Method == http.MethodHead {
						// Existing Put probes the configured bucket first.
					} else {
						expectedPrefix := "/physical/"
						if prefix != "" {
							expectedPrefix += prefix + "/"
						}
						if path != expectedPrefix+"alice-downloads/same-id" && path != expectedPrefix+"bob-downloads/same-id" {
							t.Errorf("runtime operation lost actor namespace: %s %s", request.Method, path)
						}
						switch request.Method {
						case http.MethodPut:
							objects[path] = true
						case http.MethodGet:
							if !objects[path] {
								status = http.StatusNotFound
							} else {
								body = content
							}
						case http.MethodHead:
							if !objects[path] {
								status = http.StatusNotFound
							}
						case http.MethodDelete:
							delete(objects, path)
							status = http.StatusNoContent
						default:
							t.Errorf("unexpected runtime method: %s", request.Method)
						}
					}
					return &http.Response{
						StatusCode: status, Status: http.StatusText(status), Request: request,
						Header:        http.Header{"Content-Length": {strconv.Itoa(len(body))}, "Etag": {`"receipt"`}},
						ContentLength: int64(len(body)), Body: io.NopCloser(strings.NewReader(body)),
					}, nil
				})
				client := s3.New(s3.Options{
					BaseEndpoint: aws.String("http://storage.invalid"), Region: "us-east-1", UsePathStyle: true,
					Credentials:      credentials.NewStaticCredentialsProvider("test", "test", ""),
					RetryMaxAttempts: 1, HTTPClient: &http.Client{Transport: transport},
				})
				var original Storage
				if kind == "s3" {
					original = &S3Storage{client: client, config: serverconfig.S3Config{Bucket: "physical", PrefixPath: prefix}}
				} else {
					original = &OSSStorage{client: client, bucket: "physical", prefixPath: prefix}
				}
				store := ForRuntimeUploads(original)

				for _, actor := range []string{"alice-downloads", "bob-downloads"} {
					if err := store.Put(t.Context(), actor, "same-id", []byte(content)); err != nil {
						t.Fatal(err)
					}
					data, err := store.Get(t.Context(), actor, "same-id")
					if err != nil || string(data) != content {
						t.Fatalf("runtime Get failed: %s %v", data, err)
					}
					if exists, err := store.ObjectExists(t.Context(), actor, "same-id"); !exists || err != nil {
						t.Fatalf("runtime HEAD failed: %t %v", exists, err)
					}
				}
				if len(objects) != 2 {
					t.Fatal("same upload ID overwrote another actor's object")
				}
				if err := store.Remove(t.Context(), "alice-downloads", "same-id"); err != nil {
					t.Fatal(err)
				}
				if exists, err := store.ObjectExists(t.Context(), "alice-downloads", "same-id"); exists || err != nil {
					t.Fatalf("alice cleanup was not confirmed: %t %v", exists, err)
				}
				if exists, err := store.ObjectExists(t.Context(), "bob-downloads", "same-id"); !exists || err != nil {
					t.Fatalf("alice cleanup removed bob's object: %t %v", exists, err)
				}
				if err := store.Remove(t.Context(), "bob-downloads", "same-id"); err != nil {
					t.Fatal(err)
				}
				if len(objects) != 0 {
					t.Fatal("runtime Remove used a different key mapping")
				}
				ctx, cancel := context.WithCancel(t.Context())
				cancel()
				before := requestCount
				if err := store.Remove(ctx, "alice-downloads", "same-id"); !errors.Is(err, context.Canceled) {
					t.Fatalf("cancelled remove succeeded: %v", err)
				}
				if _, err := store.ObjectExists(ctx, "alice-downloads", "same-id"); !errors.Is(err, context.Canceled) {
					t.Fatalf("cancelled probe succeeded: %v", err)
				}
				if requestCount != before {
					t.Fatal("cancelled operation reached storage")
				}
				for _, actor := range []string{"alice-downloads", "bob-downloads"} {
					path := "/physical/"
					if prefix != "" {
						path += prefix + "/"
					}
					path += actor + "/same-id"
					for _, method := range []string{http.MethodPut, http.MethodGet, http.MethodHead, http.MethodDelete} {
						if calls[method+" "+path] == 0 {
							t.Errorf("missing mapped lifecycle operation: %s %s", method, path)
						}
					}
				}
			})
		}
	}
}

func TestRuntimeUploadAdapterLeavesNamespacePreservingStoresUnchanged(t *testing.T) {
	for name, store := range map[string]Storage{
		"nil": nil, "minio": &MinioStorage{bucket: "physical"}, "s3-bucket-per-actor": &S3Storage{},
		"s3-prefix": &S3Storage{config: serverconfig.S3Config{Bucket: "physical", PrefixPath: "prefix"}}, "oss-bucket-per-actor": &OSSStorage{},
	} {
		t.Run(name, func(t *testing.T) {
			if ForRuntimeUploads(store) != store {
				t.Fatal("namespace-preserving store was wrapped")
			}
		})
	}
	s3Store := &S3Storage{config: serverconfig.S3Config{Bucket: "physical"}}
	ossStore := &OSSStorage{bucket: "physical", prefixPath: "prefix"}
	ForRuntimeUploads(s3Store)
	ForRuntimeUploads(ossStore)
	if bucket, key := s3Store.resolveBucketAndPath("ordinary-files", "object"); bucket != "physical" || key != "ordinary-files/object" {
		t.Fatal("runtime adapter changed ordinary S3 resolution", bucket, key)
	}
	if bucket, key := ossStore.resolveBucketAndPath("ordinary-files", "object"); bucket != "physical" || key != "prefix/object" {
		t.Fatal("runtime adapter changed ordinary OSS resolution", bucket, key)
	}
}

func TestRuntimeUploadAdapterS3ConfigurationSnapshotHonorsExplicitEmptyValues(t *testing.T) {
	for _, entry := range []struct {
		name, bucket, prefix string
	}{
		{"configured-bucket", "physical", ""},
		{"configured-prefix", "physical", "prefix"},
		{"empty-bucket", "", "prefix"},
		{"empty-prefix", "physical", ""},
		{"both-empty", "", ""},
	} {
		t.Run(entry.name, func(t *testing.T) {
			configuration := serverconfig.S3Config{Bucket: entry.bucket, PrefixPath: entry.prefix}
			initial := configuration
			original := &S3Storage{config: configuration}
			runtime := ForRuntimeUploads(original)
			if runtime != original {
				t.Fatal("S3 namespace must not be applied twice")
			}
			configuration.Bucket, configuration.PrefixPath = "changed", "changed"
			if original.config != initial {
				t.Fatal("caller mutated S3 snapshot")
			}
			wantBucket, wantKey := "tenant", "key"
			if entry.bucket != "" {
				wantBucket = entry.bucket
				wantKey = "tenant/key"
			}
			if entry.prefix != "" {
				wantKey = entry.prefix + "/tenant/key"
			}
			if bucket, key := original.resolveBucketAndPath("tenant", "key"); bucket != wantBucket || key != wantKey {
				t.Fatalf("resolved %q/%q, want %q/%q", bucket, key, wantBucket, wantKey)
			}
		})
	}
}
