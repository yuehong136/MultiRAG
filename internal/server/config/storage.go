package config

import (
	"fmt"
	"net"
	"os"
	"strconv"
	"strings"

	"multirag/internal/common"

	"github.com/spf13/viper"
)

type StorageType string

// StorageConfig holds all storage-related configurations
type StorageConfig struct {
	Type  StorageType  `mapstructure:"type"`
	Minio *MinioConfig `mapstructure:"minio"`
	S3    *S3Config    `mapstructure:"s3"`
	OSS   *OSSConfig   `mapstructure:"oss"`
	GCS   *GCSConfig   `mapstructure:"gcs"`
}

const (
	StorageOSS   StorageType = "oss"
	StorageS3    StorageType = "s3"
	StorageMinio StorageType = "minio"
	StorageGCS   StorageType = "gcs"
)

// OSSConfig holds Aliyun OSS storage configuration
// OSS is compatible with S3 API
type OSSConfig struct {
	AccessKey        string `mapstructure:"access_key"`        // OSS Access Key ID
	SecretKey        string `mapstructure:"secret_key"`        // OSS Secret Access Key
	EndpointURL      string `mapstructure:"endpoint_url"`      // OSS Endpoint (e.g., "https://oss-cn-hangzhou.aliyuncs.com")
	Region           string `mapstructure:"region"`            // Region (e.g., "cn-hangzhou")
	Bucket           string `mapstructure:"bucket"`            // Default bucket (optional)
	PrefixPath       string `mapstructure:"prefix_path"`       // Path prefix (optional)
	SignatureVersion string `mapstructure:"signature_version"` // Signature version
	AddressingStyle  string `mapstructure:"addressing_style"`  // Addressing style
}

type GCSConfig struct {
	Bucket      string `mapstructure:"bucket"`       // Physical bucket
	PrefixPath  string `mapstructure:"prefix_path"`  // Path prefix (optional)
	EndpointURL string `mapstructure:"endpoint_url"` // Custom endpoint (optional)
}

// MinioConfig holds MinIO storage configuration
type MinioConfig struct {
	Host       string `mapstructure:"host"`        // MinIO server host (e.g., "localhost:9000")
	User       string `mapstructure:"user"`        // Access key
	Password   string `mapstructure:"password"`    // Secret key
	Secure     bool   `mapstructure:"secure"`      // Use HTTPS
	Verify     bool   `mapstructure:"verify"`      // Verify SSL certificates
	Region     string `mapstructure:"region"`      // Region (optional)
	Bucket     string `mapstructure:"bucket"`      // Default bucket (optional)
	PrefixPath string `mapstructure:"prefix_path"` // Path prefix (optional)
}

// S3Config holds AWS S3 storage configuration
type S3Config struct {
	AccessKey        string `mapstructure:"access_key"`        // AWS Access Key ID
	SecretKey        string `mapstructure:"secret_key"`        // AWS Secret Access Key
	Region           string `mapstructure:"region_name"`       // AWS Region
	SessionToken     string `mapstructure:"session_token"`     // AWS Session Token (optional)
	EndpointURL      string `mapstructure:"endpoint_url"`      // Custom endpoint (optional)
	SignatureVersion string `mapstructure:"signature_version"` // Signature version
	AddressingStyle  string `mapstructure:"addressing_style"`  // Addressing style
	Bucket           string `mapstructure:"bucket"`            // Default bucket (optional)
	PrefixPath       string `mapstructure:"prefix_path"`       // Path prefix (optional)
}

// RedisConfig Redis configuration

func (cfg StorageConfig) clone() StorageConfig {
	cfg.Minio = clonePtr(cfg.Minio)
	cfg.GCS = clonePtr(cfg.GCS)
	cfg.S3 = clonePtr(cfg.S3)
	cfg.OSS = clonePtr(cfg.OSS)
	return cfg
}

func (s *StorageConfig) resolve(v *viper.Viper) error {
	if err := readSection(v, "minio", &s.Minio); err != nil {
		return err
	}
	if err := readSection(v, "minio_0", &s.Minio); err != nil {
		return err
	}
	if err := readSection(v, "gcs", &s.GCS); err != nil {
		return err
	}
	if err := readSection(v, "s3", &s.S3); err != nil {
		return err
	}
	if s.S3 != nil && s.S3.Region == "" {
		s.S3.Region = v.GetString("s3.region")
	}
	if err := readSection(v, "oss", &s.OSS); err != nil {
		return err
	}
	if choice := common.GetEnvSmall(common.EnvStorageImpl); choice != "" {
		s.Type = StorageType(choice)
	}
	switch s.Type {
	case "":
		s.Type = StorageMinio
	case "aws_s3":
		s.Type = StorageS3
		return nil
	case StorageS3, StorageOSS:
		return nil
	case StorageMinio:
	case StorageGCS:
		if s.GCS == nil {
			s.GCS = &GCSConfig{}
		}
		for key, field := range map[string]*string{"GCS_BUCKET": &s.GCS.Bucket, "GCS_PREFIX_PATH": &s.GCS.PrefixPath, "GCS_ENDPOINT": &s.GCS.EndpointURL} {
			if value, ok := os.LookupEnv(key); ok {
				*field = value
			}
		}
		return nil
	default:
		return fmt.Errorf("invalid storage type")
	}
	address := strings.TrimSpace(common.GetEnvSmall(common.EnvMinioHost))
	region := common.GetEnvSmall(common.EnvMinioRegion)
	if address == "" && region == "" {
		return nil
	}
	if s.Minio == nil {
		return fmt.Errorf("missing MinIO configuration")
	}
	if address != "" {
		address = minioEndpoint(address, s.Minio.Host)
		host, port, err := net.SplitHostPort(address)
		n, parseErr := strconv.ParseUint(port, 10, 16)
		if err != nil || !common.ValidServiceHost(host) || parseErr != nil || n == 0 {
			return fmt.Errorf("invalid MINIO_HOST")
		}
		s.Minio.Host = address
	}
	if region != "" {
		s.Minio.Region = region
	}
	return nil
}

// minioEndpoint accepts a bare Compose DNS name or IPv6 host while keeping
// an explicit port, including an internal port different from the published one.
func minioEndpoint(host, configured string) string {
	if _, _, err := net.SplitHostPort(host); err == nil {
		return host
	}
	if strings.HasPrefix(host, "[") && strings.HasSuffix(host, "]") && net.ParseIP(host[1:len(host)-1]) != nil {
		host = host[1 : len(host)-1]
	}
	if strings.Contains(host, ":") && net.ParseIP(host) == nil {
		return host
	}
	_, port, err := net.SplitHostPort(configured)
	if err != nil || port == "" {
		port = "9000"
	}
	return net.JoinHostPort(host, port)
}
