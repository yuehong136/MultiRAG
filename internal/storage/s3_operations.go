package storage

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"net/url"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/s3"
)

// Aliyun OSS and S3 use the same SDK. Their bucket and key resolution remains
// provider-specific, including whether the physical bucket is shared.
func s3BucketExists(ctx context.Context, client *s3.Client, bucket string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if client == nil {
		return false, errors.New("storage is not initialized")
	}
	_, err := client.HeadBucket(ctx, &s3.HeadBucketInput{Bucket: aws.String(bucket)})
	if isObjectNotFound(err) {
		return false, nil
	}
	return err == nil, err
}

func putS3Object(ctx context.Context, client *s3.Client, bucket, key string, data []byte, create func(context.Context, string) error) error {
	return retryStorage(ctx, 2, func() error {
		exists, err := s3BucketExists(ctx, client, bucket)
		if err != nil {
			return err
		}
		if !exists {
			if err = ctx.Err(); err != nil {
				return err
			}
			if err = create(ctx, bucket); err != nil {
				return err
			}
		}
		if err = ctx.Err(); err != nil {
			return err
		}
		_, err = client.PutObject(ctx, &s3.PutObjectInput{Bucket: aws.String(bucket), Key: aws.String(key), Body: bytes.NewReader(data)})
		return err
	})
}

func presignS3Get(ctx context.Context, client *s3.Client, bucket, key string, expires time.Duration) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if client == nil {
		return "", errors.New("storage is not initialized")
	}
	signer := s3.NewPresignClient(client)
	var signed string
	err := retryStorage(ctx, 10, func() error {
		req, err := signer.PresignGetObject(ctx, &s3.GetObjectInput{Bucket: aws.String(bucket), Key: aws.String(key)}, s3.WithPresignExpires(expires))
		if err != nil {
			return err
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		signed = req.URL
		return nil
	})
	return signed, err
}

func deleteS3Object(ctx context.Context, client *s3.Client, bucket, key string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if client == nil {
		return errors.New("storage is not initialized")
	}
	_, err := client.DeleteObject(ctx, &s3.DeleteObjectInput{Bucket: aws.String(bucket), Key: aws.String(key)})
	return err
}

func listS3Objects(ctx context.Context, client *s3.Client, bucket, prefix string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	names := []string{}
	err := visitS3Objects(ctx, client, bucket, prefix, func(key string) error {
		if name := strings.TrimPrefix(key, prefix); name != "" {
			names = append(names, name)
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return names, nil
}

func visitS3Objects(ctx context.Context, client *s3.Client, bucket, prefix string, visit func(string) error) error {
	if client == nil {
		return errors.New("storage is not initialized")
	}
	pages := s3.NewListObjectsV2Paginator(client, &s3.ListObjectsV2Input{Bucket: aws.String(bucket), Prefix: aws.String(prefix)})
	for pages.HasMorePages() {
		if err := ctx.Err(); err != nil {
			return err
		}
		page, err := pages.NextPage(ctx)
		if err != nil {
			return err
		}
		for _, obj := range page.Contents {
			key := aws.ToString(obj.Key)
			if key == "" || !strings.HasPrefix(key, prefix) {
				return errors.New("object outside requested prefix")
			}
			if err = ctx.Err(); err != nil {
				return err
			}
			if err = visit(key); err != nil {
				return err
			}
		}
		if aws.ToBool(page.IsTruncated) && aws.ToString(page.NextContinuationToken) == "" {
			return errors.New("missing object continuation token")
		}
	}
	return ctx.Err()
}

func removeS3Bucket(ctx context.Context, client *s3.Client, bucket, prefix string, shared bool) error {
	exists, err := s3BucketExists(ctx, client, bucket)
	if err != nil || !exists {
		return err
	}
	if shared && prefix == "" {
		return errors.New("empty prefix in shared bucket")
	}
	err = visitS3Objects(ctx, client, bucket, prefix, func(key string) error {
		return deleteS3Object(ctx, client, bucket, key)
	})
	if err != nil || shared {
		return err
	}
	return deletePhysicalBucket(ctx, client, bucket)
}

func deletePhysicalBucket(ctx context.Context, client *s3.Client, bucket string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if client == nil {
		return errors.New("storage is not initialized")
	}
	_, err := client.DeleteBucket(ctx, &s3.DeleteBucketInput{Bucket: aws.String(bucket)})
	if isObjectNotFound(err) {
		return nil
	}
	return err
}

func copyS3Object(ctx context.Context, client *s3.Client, srcBucket, srcPath, destBucket, destPath string) bool {
	if ctx.Err() != nil || client == nil {
		return false
	}
	// Escape individual path components without losing the key's slash boundaries.
	parts := strings.Split(srcPath, "/")
	for i := range parts {
		parts[i] = url.PathEscape(parts[i])
	}
	source := fmt.Sprintf("%s/%s", srcBucket, strings.Join(parts, "/"))
	_, err := client.CopyObject(ctx, &s3.CopyObjectInput{Bucket: aws.String(destBucket), Key: aws.String(destPath), CopySource: aws.String(source)})
	return err == nil
}
