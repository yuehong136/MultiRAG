package storage

import (
	"context"
	"fmt"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/s3"
)

// Readiness probes the configured store without creating objects or buckets.
func Readiness(ctx context.Context) error {
	return readinessFor(ctx, GetStorageFactory().GetStorage())
}

func readinessFor(ctx context.Context, store Storage) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	switch s := store.(type) {
	case *GCSStorage:
		if s == nil || s.client == nil {
			return fmt.Errorf("storage is not initialized")
		}
		_, err := s.client.Bucket(s.config.Bucket).Attrs(ctx)
		return err
	case *MemoryStorage:
		if s == nil {
			return fmt.Errorf("storage is not initialized")
		}
		return nil
	case *MinioStorage:
		if s == nil || s.client == nil {
			return fmt.Errorf("storage is not initialized")
		}
		if s.bucket != "" {
			exists, err := s.client.BucketExists(ctx, s.bucket)
			if err != nil {
				return err
			}
			if !exists {
				return fmt.Errorf("storage bucket unavailable")
			}
			return nil
		}
		_, err := s.client.ListBuckets(ctx)
		return err
	case *S3Storage:
		if s == nil || s.client == nil {
			return fmt.Errorf("storage is not initialized")
		}
		// A bucket-scoped probe does not need account-wide listing rights.
		once := func(o *s3.Options) { o.RetryMaxAttempts = 1 }
		if s.config.Bucket != "" {
			_, err := s.client.HeadBucket(ctx, &s3.HeadBucketInput{Bucket: aws.String(s.config.Bucket)}, once)
			return err
		}
		_, err := s.client.ListBuckets(ctx, &s3.ListBucketsInput{}, once)
		return err
	case *OSSStorage:
		if s == nil || s.client == nil {
			return fmt.Errorf("storage is not initialized")
		}
		if s.bucket != "" {
			_, err := s.client.HeadBucket(ctx, &s3.HeadBucketInput{Bucket: aws.String(s.bucket)})
			return err
		}
		_, err := s.client.ListBuckets(ctx, &s3.ListBucketsInput{})
		return err
	default:
		return fmt.Errorf("storage is not initialized or has no readiness probe")
	}
}
