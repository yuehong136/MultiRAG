package storage

import (
	"context"
	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/testsupport"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
)

func TestAfter7fbStorageReadinessIsReadOnly(t *testing.T) {
	for _, kind := range []string{"s3", "oss", "minio"} {
		t.Run(kind, func(t *testing.T) {
			j := testsupport.NewCase(t)
			var calls atomic.Int64
			var fail atomic.Bool
			live := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				if r.Method != "HEAD" || !strings.HasPrefix(r.URL.Path, "/owned-bucket") {
					t.Error("readiness mutated storage or used wrong scope", r.Method, r.URL.Path)
				}
				if fail.Load() {
					w.WriteHeader(403)
					return
				}
				w.WriteHeader(200)
			}))
			client := s3.New(s3.Options{BaseEndpoint: aws.String(live.URL), Region: "us-east-1", Credentials: credentials.NewStaticCredentialsProvider("owned", "owned", ""), UsePathStyle: true, RetryMaxAttempts: 1})
			var store Storage
			var err error
			switch kind {
			case "s3":
				store = &S3Storage{client: client, config: serverconfig.S3Config{Bucket: "owned-bucket"}}
			case "oss":
				store = &OSSStorage{client: client, bucket: "owned-bucket"}
			case "minio":
				store, err = NewMinioStorage(serverconfig.MinioConfig{Host: live.Listener.Addr().String(), User: "owned", Password: "owned-password", Bucket: "owned-bucket", Region: "us-east-1"})
				if err != nil {
					t.Fatal(err)
				}
			}
			if err = readinessFor(t.Context(), store); err != nil {
				t.Fatal(err)
			}
			fail.Store(true)
			if err = readinessFor(t.Context(), store); err == nil {
				t.Fatal("permission failure reported healthy")
			}
			ctx, cancel := context.WithCancel(t.Context())
			cancel()
			if err = readinessFor(ctx, store); err == nil {
				t.Fatal("cancelled probe succeeded")
			}
			j.Event("controlled-storage-readback", map[string]any{"requests": calls.Load(), "methods": "HEAD only", "objects_created": 0})
		})
	}
}
