package storage

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/minio/minio-go/v7"
)

func (m *MinioStorage) Get(ctx context.Context, bucket, key string, _ ...string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if m == nil || m.client == nil {
		return nil, fmt.Errorf("storage is not initialized")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	bucket, key = m.resolveBucketAndPath(bucket, key)
	var data []byte
	err := retryStorage(ctx, 2, func() error {
		object, err := m.client.GetObject(ctx, bucket, key, minio.GetObjectOptions{})
		if err != nil {
			return readMinioError(err)
		}
		data, err = readObjectBody(ctx, object)
		if err != nil {
			return readMinioError(err)
		}
		return nil
	})
	return data, err
}

func readMinioError(err error) error {
	var response minio.ErrorResponse
	if !errors.As(err, &response) {
		return err
	}
	switch response.Code {
	case "NoSuchKey", "NoSuchObject", "NoSuchBucket", "NotFound":
		return ErrNotFound
	}
	return err
}

func readS3Object(ctx context.Context, client *s3.Client, bucket, key string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if client == nil {
		return nil, fmt.Errorf("storage is not initialized")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	var data []byte
	err := retryStorage(ctx, 2, func() error {
		object, err := client.GetObject(ctx, &s3.GetObjectInput{Bucket: aws.String(bucket), Key: aws.String(key)})
		if err != nil {
			if isObjectNotFound(err) {
				return ErrNotFound
			}
			return err
		}
		data, err = readObjectBody(ctx, object.Body)
		return err
	})
	return data, err
}

func (s *S3Storage) Get(ctx context.Context, bucket, key string, _ ...string) ([]byte, error) {
	if s == nil {
		return nil, fmt.Errorf("storage is not initialized")
	}
	bucket, key = s.resolveBucketAndPath(bucket, key)
	return readS3Object(ctx, s.client, bucket, key)
}
func (o *OSSStorage) Get(ctx context.Context, bucket, key string, _ ...string) ([]byte, error) {
	if o == nil {
		return nil, fmt.Errorf("storage is not initialized")
	}
	bucket, key = o.resolveBucketAndPath(bucket, key)
	return readS3Object(ctx, o.client, bucket, key)
}
