#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

import logging
import time
from io import BytesIO

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from common import settings
from common.decorator import singleton


@singleton
class MultiRAGOSS:
    def __init__(self):
        self.conn = None
        self.oss_config = settings.OSS
        self.access_key = self.oss_config.get("access_key", None)
        self.secret_key = self.oss_config.get("secret_key", None)
        self.endpoint_url = self.oss_config.get("endpoint_url", None)
        self.region = self.oss_config.get("region", None)
        self.bucket = self.oss_config.get("bucket", None)
        self.prefix_path = self.oss_config.get("prefix_path", None)
        self.signature_version = self.oss_config.get("signature_version", None)
        self.addressing_style = self.oss_config.get("addressing_style", None)
        self.__open__()

    @staticmethod
    def use_default_bucket(method):
        def wrapper(self, bucket, *args, **kwargs):
            # If there is a default bucket, use the default bucket
            actual_bucket = self.bucket if self.bucket else bucket
            return method(self, actual_bucket, *args, **kwargs)

        return wrapper

    @staticmethod
    def use_prefix_path(method):
        def wrapper(self, bucket, fnm, *args, **kwargs):
            # If the prefix path is set, use the prefix path
            fnm = f"{self.prefix_path}/{fnm}" if self.prefix_path else fnm
            return method(self, bucket, fnm, *args, **kwargs)

        return wrapper

    def __open__(self):
        try:
            if self.conn:
                self.__close__()
        except Exception:
            pass

        try:
            config_kwargs = {}

            if self.signature_version:
                config_kwargs["signature_version"] = self.signature_version
            if self.addressing_style:
                config_kwargs["s3"] = {"addressing_style": self.addressing_style}

            config = Config(**config_kwargs) if config_kwargs else None

            # Reference：https://help.aliyun.com/zh/oss/developer-reference/use-amazon-s3-sdks-to-access-oss
            self.conn = boto3.client("s3", region_name=self.region, aws_access_key_id=self.access_key, aws_secret_access_key=self.secret_key, endpoint_url=self.endpoint_url, config=config_kwargs)
        except Exception:
            logging.exception(f"Fail to connect at region {self.region}")

    def __close__(self):
        del self.conn
        self.conn = None

    @use_default_bucket
    def bucket_exists(self, bucket):
        try:
            logging.debug(f"head_bucket bucketname {bucket}")
            self.conn.head_bucket(Bucket=bucket)
            exists = True
        except ClientError:
            logging.exception(f"head_bucket error {bucket}")
            exists = False
        return exists

    def probe(self) -> bool:
        if self.bucket:
            return self.bucket_exists(self.bucket)
        self.conn.list_buckets()
        return True

    def health(self):
        bucket = self.bucket
        fnm = "txtxtxtxt1"
        fnm, binary = f"{self.prefix_path}/{fnm}" if self.prefix_path else fnm, b"_t@@@1"
        if not self.bucket_exists(bucket):
            self.conn.create_bucket(Bucket=bucket)
            logging.debug(f"create bucket {bucket} ********")

        r = self.conn.upload_fileobj(BytesIO(binary), bucket, fnm)
        return r

    def list_objects(self, bucket: str) -> list[str]:
        # A shared bucket without a logical namespace cannot be enumerated safely.
        if self.bucket and bucket != self.bucket:
            raise ValueError("No isolated prefix for this bucket")
        prefix = f"{self.prefix_path}/" if self.prefix_path else ""
        pages = self.conn.get_paginator("list_objects_v2").paginate(Bucket=self.bucket or bucket, Prefix=prefix)
        return [item["Key"][len(prefix) :] for page in pages for item in page.get("Contents", []) if item["Key"].startswith(prefix) and item["Key"] != prefix]

    def get_properties(self, bucket, key):
        return {}

    def list(self, bucket, dir, recursive=True):
        return []

    @use_prefix_path
    @use_default_bucket
    def put(self, bucket, fnm, binary, tenant_id=None):
        logging.debug(f"bucket name {bucket}; filename :{fnm}:")
        for _ in range(1):
            try:
                if not self.bucket_exists(bucket):
                    self.conn.create_bucket(Bucket=bucket)
                    logging.info(f"create bucket {bucket} ********")
                r = self.conn.upload_fileobj(BytesIO(binary), bucket, fnm)

                return r
            except Exception:
                logging.exception(f"Fail put {bucket}/{fnm}")
                self.__open__()
                time.sleep(1)

    @use_prefix_path
    @use_default_bucket
    def rm(self, bucket: str, fnm: str, tenant_id: str | None = None) -> None:
        try:
            self.conn.delete_object(Bucket=bucket, Key=fnm)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "NoSuchBucket", "NotFound", "404"}:
                return
            raise
        except Exception:
            logging.exception(f"Fail rm {bucket}/{fnm}")
            raise

    @use_prefix_path
    @use_default_bucket
    def get(self, bucket, fnm, tenant_id=None):
        for _ in range(1):
            try:
                r = self.conn.get_object(Bucket=bucket, Key=fnm)
                object_data = r["Body"].read()
                return object_data
            except Exception:
                logging.exception(f"fail get {bucket}/{fnm}")
                self.__open__()
                time.sleep(1)
        return None

    @use_prefix_path
    @use_default_bucket
    def get_bytes(self, bucket: str, fnm: str, tenant_id: str | None = None) -> bytes | None:
        """Keep the existing prefix mapping and distinguish missing objects from failures."""
        body = None
        try:
            body = self.conn.get_object(Bucket=bucket, Key=fnm)["Body"]
            return body.read()
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "NoSuchBucket", "NotFound", "404"}:
                return None
            raise
        finally:
            if body is not None:
                body.close()

    @use_prefix_path
    @use_default_bucket
    def obj_exist(self, bucket, fnm, tenant_id=None):
        try:
            if self.conn.head_object(Bucket=bucket, Key=fnm):
                return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                return False
            else:
                raise

    @use_prefix_path
    @use_default_bucket
    def get_presigned_url(self, bucket, fnm, expires, tenant_id=None):
        for _ in range(10):
            try:
                r = self.conn.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": fnm}, ExpiresIn=expires)

                return r
            except Exception:
                logging.exception(f"fail get url {bucket}/{fnm}")
                self.__open__()
                time.sleep(1)
        return None
