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
)

// OSSStorage implements Storage interface for Aliyun OSS
// OSS uses S3-compatible API
type OSSStorage struct {
	client     *s3.Client
	bucket     string
	prefixPath string
	config     serverconfig.OSSConfig
}

// NewOSSStorage creates a new OSS storage instance
func NewOSSStorage(ctx context.Context, cfg serverconfig.OSSConfig) (*OSSStorage, error) {
	storage := &OSSStorage{
		bucket:     cfg.Bucket,
		prefixPath: cfg.PrefixPath,
		config:     cfg,
	}

	if err := storage.connect(ctx); err != nil {
		return nil, err
	}

	return storage, nil
}

func (*OSSStorage) Type() string { return "oss" }

func (o *OSSStorage) connect(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}

	// Create static credentials
	creds := credentials.NewStaticCredentialsProvider(
		o.config.AccessKey,
		o.config.SecretKey,
		"",
	)

	// Load configuration
	cfg, err := config.LoadDefaultConfig(ctx,
		config.WithRegion(o.config.Region),
		config.WithCredentialsProvider(creds),
	)
	if err != nil {
		return fmt.Errorf("failed to load OSS config: %w", err)
	}

	// Create S3 client with OSS endpoint
	o.client = s3.NewFromConfig(cfg, func(opts *s3.Options) {
		opts.UsePathStyle = o.config.AddressingStyle == "path"
		opts.BaseEndpoint = aws.String(o.config.EndpointURL)
	})

	return nil
}

func (o *OSSStorage) resolveBucketAndPath(bucket, fnm string) (string, string) {
	actualBucket := bucket
	if o.bucket != "" {
		actualBucket = o.bucket
	}

	actualPath := fnm
	if o.prefixPath != "" {
		actualPath = fmt.Sprintf("%s/%s", o.prefixPath, fnm)
	}

	return actualBucket, actualPath
}

func (o *OSSStorage) createBucket(ctx context.Context, bucket string) error {
	_, err := o.client.CreateBucket(ctx, &s3.CreateBucketInput{Bucket: aws.String(bucket)})
	return err
}

func (o *OSSStorage) Health(ctx context.Context) bool {
	return readinessFor(ctx, o) == nil
}

func (o *OSSStorage) Put(ctx context.Context, bucket, fnm string, binary []byte, tenantID ...string) error {
	bucket, fnm = o.resolveBucketAndPath(bucket, fnm)
	return putS3Object(ctx, o.client, bucket, fnm, binary, o.createBucket)
}

func (o *OSSStorage) Remove(ctx context.Context, bucket, fnm string, tenantID ...string) error {
	bucket, fnm = o.resolveBucketAndPath(bucket, fnm)
	return deleteS3Object(ctx, o.client, bucket, fnm)
}

func (o *OSSStorage) ObjExist(ctx context.Context, bucket, key string, tenantID ...string) bool {
	exists, _ := o.ObjectExists(ctx, bucket, key)
	return exists
}

func (o *OSSStorage) GetPresignedURL(ctx context.Context, bucket, key string, expires time.Duration, tenantID ...string) (string, error) {
	bucket, key = o.resolveBucketAndPath(bucket, key)
	return presignS3Get(ctx, o.client, bucket, key, expires)
}

func (o *OSSStorage) BucketExists(ctx context.Context, bucket string) bool {
	exists, _ := o.BucketExistsWithError(ctx, bucket)
	return exists
}

func (o *OSSStorage) BucketExistsWithError(ctx context.Context, bucket string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if o.bucket != "" {
		bucket = o.bucket
	}
	return s3BucketExists(ctx, o.client, bucket)
}

func (o *OSSStorage) bucketScope(bucket string) (string, string, bool) {
	actual, prefix := o.resolveBucketAndPath(bucket, "")
	if o.bucket != "" {
		prefix += bucket + "/"
	}
	return actual, prefix, o.bucket != ""
}

func (o *OSSStorage) RemoveEmptyBucket(ctx context.Context, bucket string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if !validLogicalBucket(bucket) {
		return fmt.Errorf("invalid logical bucket")
	}
	if o.bucket != "" {
		return fmt.Errorf("cannot remove a shared OSS bucket")
	}
	return deletePhysicalBucket(ctx, o.client, bucket)
}

func (o *OSSStorage) ListObjects(ctx context.Context, bucket string, tenantID ...string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if !validLogicalBucket(bucket) {
		return nil, fmt.Errorf("invalid logical bucket")
	}
	actual, prefix, _ := o.bucketScope(bucket)
	return listS3Objects(ctx, o.client, actual, prefix)
}

func (o *OSSStorage) RemoveBucket(ctx context.Context, bucket string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if !validLogicalBucket(bucket) {
		return fmt.Errorf("invalid logical bucket")
	}
	actual, prefix, shared := o.bucketScope(bucket)
	return removeS3Bucket(ctx, o.client, actual, prefix, shared)
}

func (o *OSSStorage) Copy(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	srcBucket, srcPath = o.resolveBucketAndPath(srcBucket, srcPath)
	destBucket, destPath = o.resolveBucketAndPath(destBucket, destPath)
	return copyS3Object(ctx, o.client, srcBucket, srcPath, destBucket, destPath)
}

func (o *OSSStorage) Move(ctx context.Context, srcBucket, srcPath, destBucket, destPath string) bool {
	from, key := o.resolveBucketAndPath(srcBucket, srcPath)
	to, dst := o.resolveBucketAndPath(destBucket, destPath)
	if from == to && key == dst {
		return o.ObjExist(ctx, srcBucket, srcPath)
	}
	return copyS3Object(ctx, o.client, from, key, to, dst) && o.Remove(ctx, srcBucket, srcPath) == nil
}

func (o *OSSStorage) Close() error { return nil }
