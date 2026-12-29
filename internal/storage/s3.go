//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package storage

import (
	"context"
	"fmt"
	"time"

	serverconfig "multirag/internal/server/config"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/aws/aws-sdk-go-v2/service/s3/types"
)

// S3Storage implements Storage interface for AWS S3
type S3Storage struct {
	client *s3.Client
	config serverconfig.S3Config
}

// NewS3Storage creates a new S3 storage instance
func NewS3Storage(ctx context.Context, cfg serverconfig.S3Config) (*S3Storage, error) {
	storage := &S3Storage{
		config: cfg,
	}

	if err := storage.connect(ctx); err != nil {
		return nil, err
	}

	return storage, nil
}

func (*S3Storage) Type() string { return "s3" }

func (s *S3Storage) connect(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}

	var opts []func(*config.LoadOptions) error

	// Configure region
	if s.config.Region != "" {
		opts = append(opts, config.WithRegion(s.config.Region))
	}

	// Configure credentials if provided
	if s.config.AccessKey != "" && s.config.SecretKey != "" {
		creds := credentials.NewStaticCredentialsProvider(
			s.config.AccessKey,
			s.config.SecretKey,
			s.config.SessionToken,
		)
		opts = append(opts, config.WithCredentialsProvider(creds))
	}

	// Load configuration
	cfg, err := config.LoadDefaultConfig(ctx, opts...)
	if err != nil {
		return fmt.Errorf("failed to load AWS config: %w", err)
	}

	// Create S3 client with custom endpoint if provided
	clientOpts := []func(*s3.Options){}
	if s.config.EndpointURL != "" {
		clientOpts = append(clientOpts, func(o *s3.Options) {
			o.UsePathStyle = s.config.AddressingStyle == "path"
			o.BaseEndpoint = aws.String(s.config.EndpointURL)
		})
	}

	s.client = s3.NewFromConfig(cfg, clientOpts...)
	return nil
}

func (s *S3Storage) resolveBucketAndPath(bucket, fnm string) (string, string) {
	physical := bucket
	if s.config.Bucket != "" {
		physical = s.config.Bucket
	}
	if s.config.Bucket != "" || s.config.PrefixPath != "" {
		fnm = bucket + "/" + fnm
		if s.config.PrefixPath != "" {
			fnm = s.config.PrefixPath + "/" + fnm
		}
	}
	return physical, fnm
}

func (s *S3Storage) createBucket(ctx context.Context, bucket string) error {
	input := &s3.CreateBucketInput{Bucket: aws.String(bucket)}
	region := s.client.Options().Region
	if region != "" && region != "us-east-1" && region != "auto" {
		input.CreateBucketConfiguration = &types.CreateBucketConfiguration{
			LocationConstraint: types.BucketLocationConstraint(region),
		}
	}
	_, err := s.client.CreateBucket(ctx, input)
	return err
}

func (s *S3Storage) Health(ctx context.Context) bool {
	return readinessFor(ctx, s) == nil
}

func (s *S3Storage) Put(ctx context.Context, bucket, fnm string, binary []byte, tenantID ...string) error {
	bucket, fnm = s.resolveBucketAndPath(bucket, fnm)
	return putS3Object(ctx, s.client, bucket, fnm, binary, s.createBucket)
}

func (s *S3Storage) Remove(ctx context.Context, bucket, fnm string, tenantID ...string) error {
	bucket, fnm = s.resolveBucketAndPath(bucket, fnm)
	return deleteS3Object(ctx, s.client, bucket, fnm)
}

func (s *S3Storage) ObjExist(ctx context.Context, bucket, key string, tenantID ...string) bool {
	exists, _ := s.ObjectExists(ctx, bucket, key)
	return exists
}

func (s *S3Storage) GetPresignedURL(ctx context.Context, bucket, key string, expires time.Duration, tenantID ...string) (string, error) {
	bucket, key = s.resolveBucketAndPath(bucket, key)
	return presignS3Get(ctx, s.client, bucket, key, expires)
}

func (s *S3Storage) BucketExists(ctx context.Context, bucket string) bool {
	exists, _ := s.BucketExistsWithError(ctx, bucket)
	return exists
}

func (s *S3Storage) BucketExistsWithError(ctx context.Context, bucket string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if s.config.Bucket != "" {
		bucket = s.config.Bucket
	}
	return s3BucketExists(ctx, s.client, bucket)
}

func (s *S3Storage) RemoveEmptyBucket(ctx context.Context, bucket string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if !validLogicalBucket(bucket) {
		return fmt.Errorf("invalid logical bucket")
	}
	actual, prefix := s.resolveBucketAndPath(bucket, "")
	if s.config.Bucket == "" {
		return deletePhysicalBucket(ctx, s.client, actual)
	}
	exists, err := s3BucketExists(ctx, s.client, actual)
	if err != nil || !exists {
		return err
	}
	page, err := s.client.ListObjectVersions(ctx, &s3.ListObjectVersionsInput{Bucket: aws.String(actual), Prefix: aws.String(prefix), MaxKeys: aws.Int32(1)})
	if err != nil {
		return err
	}
	if len(page.Versions) > 0 || len(page.DeleteMarkers) > 0 || aws.ToBool(page.IsTruncated) {
		return fmt.Errorf("S3 logical bucket %q is not empty", bucket)
	}
	return ctx.Err()
}

func (s *S3Storage) ListObjects(ctx context.Context, bucket string, tenantID ...string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if !validLogicalBucket(bucket) {
		return nil, fmt.Errorf("invalid logical bucket")
	}
	actual, prefix := s.resolveBucketAndPath(bucket, "")
	return listS3Objects(ctx, s.client, actual, prefix)
}

func (s *S3Storage) RemoveBucket(ctx context.Context, bucket string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if !validLogicalBucket(bucket) {
		return fmt.Errorf("invalid logical bucket")
	}
	actual, prefix := s.resolveBucketAndPath(bucket, "")
	return removeS3Bucket(ctx, s.client, actual, prefix, s.config.Bucket != "")
}

func (s *S3Storage) Copy(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	srcBucket, srcPath = s.resolveBucketAndPath(srcBucket, srcPath)
	destBucket, destPath = s.resolveBucketAndPath(destBucket, destPath)
	return copyS3Object(ctx, s.client, srcBucket, srcPath, destBucket, destPath)
}

func (s *S3Storage) Move(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	from, key := s.resolveBucketAndPath(srcBucket, srcPath)
	to, dst := s.resolveBucketAndPath(destBucket, destPath)
	if from == to && key == dst {
		return s.ObjExist(ctx, srcBucket, srcPath)
	}
	return copyS3Object(ctx, s.client, from, key, to, dst) && s.Remove(ctx, srcBucket, srcPath) == nil
}

func (s *S3Storage) Close() error { return nil }
