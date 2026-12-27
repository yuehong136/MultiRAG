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

package server

import (
	"errors"
	"fmt"
	"math"
	"net"
	"net/mail"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"

	"multirag/internal/common"
	"multirag/internal/engine/clickhouse"

	"github.com/spf13/viper"
	"go.uber.org/zap"
)

// DefaultConnectTimeout default connection timeout for external services
const DefaultConnectTimeout = 5 * time.Second

// AuthenticationConfig controls local password login and registration.
type AuthenticationConfig struct {
	DisablePasswordLogin    bool     `mapstructure:"disable_password_login"`
	EnableRegister          bool     `mapstructure:"enable_register"`
	PasswordRecoveryOrigins []string `mapstructure:"password_recovery_origins"`
}

// GeneralConfig holds the resolved intervals used by running services.
type GeneralConfig struct {
	HeartbeatInterval time.Duration `mapstructure:"-"`
}

// Config application configuration
type Config struct {
	General          GeneralConfig          `mapstructure:"general"`
	ClickHouse       ClickHouseConfig       `mapstructure:"clickhouse"`
	OTel             OTelConfig             `mapstructure:"otel"`
	SMTP             common.SMTPConfig      `mapstructure:"smtp"`
	Authentication   AuthenticationConfig   `mapstructure:"authentication"`
	Server           ServerConfig           `mapstructure:"server"`
	Database         DatabaseConfig         `mapstructure:"database"`
	Redis            RedisConfig            `mapstructure:"redis"`
	Nats             NatsConfig             `mapstructure:"nats"`
	FileSyncer       FileSyncerConfig       `mapstructure:"file_syncer"`
	Ingestor         IngestorConfig         `mapstructure:"ingestor"`
	Log              LogConfig              `mapstructure:"log"`
	DocEngine        DocEngineConfig        `mapstructure:"doc_engine"`
	StorageEngine    StorageConfig          `mapstructure:"storage_engine"`
	RegisterEnabled  int                    `mapstructure:"register_enabled"`
	OAuth            map[string]OAuthConfig `mapstructure:"oauth"`
	Admin            AdminConfig            `mapstructure:"admin"`
	UserDefaultLLM   UserDefaultLLMConfig   `mapstructure:"user_default_llm"`
	DefaultSuperUser DefaultSuperUser       `mapstructure:"default_super_user"`
	Language         string                 `mapstructure:"language"`
}

func validServiceHost(host string) bool {
	return common.ValidServiceHost(host)
}

// ClickHouseConfig is shared with the optional native client.
type ClickHouseConfig = clickhouse.Config

// OTelConfig controls OTLP/HTTP tracing for the Go API and admin servers.
type OTelConfig struct {
	Enabled     bool    `mapstructure:"enabled"`
	Host        string  `mapstructure:"host"`
	Port        int     `mapstructure:"port"`
	SampleRatio float64 `mapstructure:"sample_ratio"`
	Secure      bool    `mapstructure:"secure"`
	Stdout      bool    `mapstructure:"stdout"`
}

// AdminConfig admin server configuration
type AdminConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"http_port"`
}

type DefaultSuperUser struct {
	Email    string `mapstructure:"email"`
	Password string `mapstructure:"password"`
	Nickname string `mapstructure:"nickname"`
}

// UserDefaultLLMConfig user default LLM configuration
type UserDefaultLLMConfig struct {
	DefaultModels DefaultModelsConfig `mapstructure:"default_models"`
}

// DefaultModelsConfig default models configuration
type DefaultModelsConfig struct {
	ChatModel       ModelConfig `mapstructure:"chat_model"`
	EmbeddingModel  ModelConfig `mapstructure:"embedding_model"`
	RerankModel     ModelConfig `mapstructure:"rerank_model"`
	ASRModel        ModelConfig `mapstructure:"asr_model"`
	Image2TextModel ModelConfig `mapstructure:"image2text_model"`
	OCRModel        ModelConfig `mapstructure:"ocr_model"`
	TTSModel        ModelConfig `mapstructure:"tts_model"`
}

// ModelConfig model configuration
type ModelConfig struct {
	Name    string `mapstructure:"name"`
	APIKey  string `mapstructure:"api_key"`
	BaseURL string `mapstructure:"base_url"`
	Factory string `mapstructure:"factory"`
}

// OAuthConfig OAuth configuration for a channel
type OAuthConfig struct {
	Type             string `mapstructure:"type"`
	ClientID         string `mapstructure:"client_id"`
	ClientSecret     string `mapstructure:"client_secret"`
	AuthorizationURL string `mapstructure:"authorization_url"`
	TokenURL         string `mapstructure:"token_url"`
	UserinfoURL      string `mapstructure:"userinfo_url"`
	RedirectURI      string `mapstructure:"redirect_uri"`
	Scope            string `mapstructure:"scope"`
	Issuer           string `mapstructure:"issuer"`
	DisplayName      string `mapstructure:"display_name"`
	Icon             string `mapstructure:"icon"`
}

// ServerConfig server configuration
type ServerConfig struct {
	Host      string `mapstructure:"host"`
	SecretKey string `mapstructure:"secret_key"`
	Mode      string `mapstructure:"mode"` // debug, release
	Port      int    `mapstructure:"port"`
}

// DatabaseConfig database configuration
type DatabaseConfig struct {
	Driver   string `mapstructure:"driver"`
	Host     string `mapstructure:"host"`
	Port     int    `mapstructure:"port"`
	Database string `mapstructure:"database"`
	Username string `mapstructure:"username"`
	Password string `mapstructure:"password"`
	Charset  string `mapstructure:"charset"`
	Schema   string `mapstructure:"schema"`
}

// LogConfig uses the service filename when Path is empty. Compress defaults to true.
type LogConfig struct {
	Level      string `mapstructure:"level"`       // debug, info, warn, error
	Format     string `mapstructure:"format"`      // json, text (reserved for future use)
	Path       string `mapstructure:"path"`        // per-binary file override; empty = use cmd/* hardcoded default
	MaxSize    int    `mapstructure:"max_size"`    // MB before rotation; default 100
	MaxBackups int    `mapstructure:"max_backups"` // retained rotated files; default 10
	MaxAge     int    `mapstructure:"max_age"`     // days; default 30
	Compress   *bool  `mapstructure:"compress"`    // gzip rotated files; nil = default true
}

// DocEngineConfig document engine configuration
type DocEngineConfig struct {
	Type     EngineType           `mapstructure:"type"`
	ES       *ElasticsearchConfig `mapstructure:"es"`
	Infinity *InfinityConfig      `mapstructure:"infinity"`
	Milvus   *MilvusConfig        `mapstructure:"milvus"`
}

// EngineType document engine type
type EngineType string

const (
	EngineElasticsearch EngineType = "elasticsearch"
	EngineInfinity      EngineType = "infinity"
	EngineMilvus        EngineType = "milvus"
)

// ElasticsearchConfig Elasticsearch configuration
type ElasticsearchConfig struct {
	CACerts  string `mapstructure:"ca_certs"`
	Hosts    string `mapstructure:"hosts"`
	Username string `mapstructure:"username"`
	Password string `mapstructure:"password"`
}

// InfinityConfig Infinity configuration
type InfinityConfig struct {
	URI                    string `mapstructure:"uri"`
	PostgresPort           int    `mapstructure:"postgres_port"`
	DBName                 string `mapstructure:"db_name"`
	MappingFileName        string `mapstructure:"mapping_file_name"`
	DocMetaMappingFileName string `mapstructure:"doc_meta_mapping_file_name"`
}

// MilvusConfig Milvus configuration
type MilvusConfig struct {
	Hosts    string `mapstructure:"hosts"`
	Username string `mapstructure:"username"`
	Password string `mapstructure:"password"`
	DBName   string `mapstructure:"db_name"`
	Token    string `mapstructure:"token"`
}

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
type RedisConfig struct {
	Host     string `mapstructure:"host"`
	Port     int    `mapstructure:"port"`
	Password string `mapstructure:"password"`
	DB       int    `mapstructure:"db"`
}

type NatsConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"port"`
}

type FileSyncerConfig struct {
	MaxConcurrentSyncs int `mapstructure:"max_concurrent_syncs"`
	SyncInterval       int `mapstructure:"sync_interval"`
}

type IngestorConfig struct {
	MQType string `mapstructure:"mq_type"`
}

var (
	globalConfig *Config
	globalViper  *viper.Viper
	zapLogger    = common.Logger
	allConfigs   []map[string]interface{}
)

// Init initialize configuration
func Init(configPath string) error {

	err := FromConfigFile(configPath)
	if err != nil {
		return err
	}

	err = FromEnvironments()
	if err != nil {
		return err
	}

	allConfigs = nil
	id := 0
	for k, v := range globalViper.AllSettings() {
		configDict, ok := v.(map[string]interface{})
		if !ok {
			continue
		}

		switch k {
		case "multirag":
			configDict["id"] = id
			configDict["name"] = fmt.Sprintf("multirag_%d", id)
			configDict["service_type"] = "multirag_server"
			configDict["extra"] = map[string]interface{}{}
			configDict["port"] = configDict["http_port"]
			delete(configDict, "http_port")
		case "es":
			// Skip if retrieval_type doesn't match doc_engine
			if globalConfig.DocEngine.Type != "elasticsearch" {
				continue
			}
			hosts := getString(configDict, "hosts")
			host, port := parseHostPort(hosts)
			username := getString(configDict, "username")
			password := getString(configDict, "password")
			configDict["id"] = id
			configDict["name"] = "elasticsearch"
			configDict["host"] = host
			configDict["port"] = port
			configDict["service_type"] = "retrieval"
			configDict["extra"] = map[string]interface{}{
				"retrieval_type": "elasticsearch",
				"username":       username,
				"password":       password,
			}
			delete(configDict, "hosts")
			delete(configDict, "username")
			delete(configDict, "password")
		case "infinity":
			// Skip if retrieval_type doesn't match doc_engine
			if globalConfig.DocEngine.Type != "infinity" {
				continue
			}
			uri := getString(configDict, "uri")
			host, port := parseHostPort(uri)
			dbName := getString(configDict, "db_name")
			if dbName == "" {
				dbName = "default_db"
			}
			configDict["id"] = id
			configDict["name"] = "infinity"
			configDict["host"] = host
			configDict["port"] = port
			configDict["service_type"] = "retrieval"
			configDict["extra"] = map[string]interface{}{
				"retrieval_type": "infinity",
				"db_name":        dbName,
			}
		case "milvus":
			// Skip if retrieval_type doesn't match doc_engine
			if globalConfig.DocEngine.Type != "milvus" {
				continue
			}
			hosts := getString(configDict, "hosts")
			host, port := parseHostPort(hosts)
			username := getString(configDict, "username")
			password := getString(configDict, "password")
			configDict["id"] = id
			configDict["name"] = "milvus"
			configDict["host"] = host
			configDict["port"] = port
			configDict["service_type"] = "retrieval"
			configDict["extra"] = map[string]interface{}{
				"retrieval_type": "milvus",
				"username":       username,
				"password":       password,
			}
			delete(configDict, "hosts")
			delete(configDict, "username")
			delete(configDict, "password")
		case "minio":
			hostPort := getString(configDict, "host")
			host, port := parseHostPort(hostPort)
			user := getString(configDict, "user")
			password := getString(configDict, "password")
			configDict["id"] = id
			configDict["name"] = "minio"
			configDict["host"] = host
			configDict["port"] = port
			configDict["service_type"] = "file_store"
			configDict["extra"] = map[string]interface{}{
				"store_type": "minio",
				"user":       user,
				"password":   password,
			}
			delete(configDict, "bucket")
			delete(configDict, "user")
			delete(configDict, "password")
		case "redis":
			hostPort := getString(configDict, "host")
			host, port := parseHostPort(hostPort)
			password := getString(configDict, "password")
			db := getInt(configDict, "db")
			configDict["id"] = id
			configDict["name"] = "redis"
			configDict["host"] = host
			configDict["port"] = port
			configDict["service_type"] = "cache"
			configDict["extra"] = map[string]interface{}{
				"database": db,
				"password": password,
			}
			delete(configDict, "password")
			delete(configDict, "db")
		case "mysql":
			host := getString(configDict, "host")
			port := getInt(configDict, "port")
			user := getString(configDict, "user")
			password := getString(configDict, "password")
			configDict["id"] = id
			configDict["name"] = "mysql"
			configDict["host"] = host
			configDict["port"] = port
			configDict["service_type"] = "meta_data"
			configDict["extra"] = map[string]interface{}{
				"meta_type": "mysql",
				"username":  user,
				"password":  password,
			}
			delete(configDict, "stale_timeout")
			delete(configDict, "max_connections")
			delete(configDict, "max_allowed_packet")
			delete(configDict, "user")
			delete(configDict, "password")
		case "postgresql":
			host := getString(configDict, "host")
			port := getInt(configDict, "port")
			user := getString(configDict, "user")
			password := getString(configDict, "password")
			configDict["id"] = id
			configDict["name"] = "postgresql"
			configDict["host"] = host
			configDict["port"] = port
			configDict["service_type"] = "meta_data"
			configDict["extra"] = map[string]interface{}{
				"meta_type": "postgresql",
				"username":  user,
				"password":  password,
			}
			delete(configDict, "stale_timeout")
			delete(configDict, "max_connections")
			delete(configDict, "user")
			delete(configDict, "password")
		case "otel":
			cfg := globalConfig.OTel
			if !cfg.Enabled {
				continue
			}
			configDict = map[string]any{"id": id, "name": "jaeger", "service_type": "tracing", "host": cfg.Host, "port": cfg.Port}
		case "clickhouse":
			cfg := globalConfig.ClickHouse
			if !cfg.Enabled {
				continue
			}
			if !cfg.ValidEndpoint() {
				cfg.Host, cfg.Port = "-", 0
			}
			configDict = map[string]any{"id": id, "name": "clickhouse", "service_type": "olap", "host": cfg.Host, "port": cfg.Port}
		case "nats":
			configDict["id"] = id
			configDict["name"] = "nats"
			configDict["host"] = globalConfig.Nats.Host
			configDict["port"] = globalConfig.Nats.Port
			configDict["service_type"] = "message_queue"
			configDict["extra"] = map[string]any{"mq_type": "nats"}
		case "ingestor":
			if globalConfig.Ingestor.MQType == "" {
				continue
			}
			configDict = map[string]any{
				"id": id, "name": "ingestor", "service_type": "ingestor",
				"extra": map[string]any{"mq_type": globalConfig.Ingestor.MQType},
			}
		case "admin":
			// Skip admin section
			continue
		default:
			// Skip unknown sections
			continue
		}

		// Set default values for empty host/port
		if configDict["host"] == "" {
			configDict["host"] = "-"
		}
		if configDict["port"] == 0 {
			configDict["port"] = "-"
		}

		delete(configDict, "secret_key")
		delete(configDict, "prefix_path")
		delete(configDict, "username")
		allConfigs = append(allConfigs, configDict)
		id++
	}
	if cfg := globalConfig.StorageEngine.S3; cfg != nil {
		host, port := s3ServiceAddress(cfg.EndpointURL)
		allConfigs = append(allConfigs, map[string]any{
			"id": id, "service_type": "file_store", "name": "s3", "host": host, "port": port,
			"extra": map[string]any{"store_type": "s3"},
		})
	}

	return nil
}

// s3ServiceAddress exposes only the network endpoint. An invalid address
// must never surface in the inventory or cause a probe against a default.
func s3ServiceAddress(endpoint string) (string, int) {
	if endpoint == "" {
		return "s3.amazonaws.com", 443
	}
	u, err := url.Parse(endpoint)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.User != nil ||
		!validServiceHost(u.Hostname()) || strings.HasSuffix(u.Host, ":") || strings.ContainsAny(endpoint, "?#") {
		return "-", 0
	}
	port := 80
	if u.Scheme == "https" {
		port = 443
	}
	if u.Port() != "" {
		port, err = strconv.Atoi(u.Port())
		if err != nil || port < 1 || port > 65535 {
			return "-", 0
		}
	}
	return u.Hostname(), port
}

func FromEnvironments() error {
	// Doc engine
	docEngine := common.GetEnvSmall(common.EnvDocEngine)
	switch docEngine {
	case "infinity":
		globalConfig.DocEngine.Type = EngineInfinity
	case "":
		// Default
		if globalConfig.DocEngine.Type == "" {
			globalConfig.DocEngine.Type = EngineMilvus
		}
	case "elasticsearch":
		globalConfig.DocEngine.Type = EngineElasticsearch
	case "milvus":
		globalConfig.DocEngine.Type = EngineMilvus
	case "opensearch":
	case "oceanbase":
		return fmt.Errorf("not implemented: %s", docEngine)
	default:
		return fmt.Errorf("invalid doc engine: %s", docEngine)
	}

	// Default super user email
	globalConfig.DefaultSuperUser.Email = "admin@multirag.com"
	superUserEmail := common.GetEnv(common.EnvDefaultSuperuserEmail)
	if superUserEmail != "" {
		_, err := mail.ParseAddress(superUserEmail)
		if err != nil {
			return fmt.Errorf("invalid super user email: %s", superUserEmail)
		}
		globalConfig.DefaultSuperUser.Email = superUserEmail
	}

	globalConfig.DefaultSuperUser.Password = "admin"
	superUserPassword := common.GetEnv(common.EnvDefaultSuperuserPassword)
	if superUserPassword != "" {
		globalConfig.DefaultSuperUser.Password = superUserPassword
	}

	globalConfig.DefaultSuperUser.Nickname = "admin"
	superUserNickname := common.GetEnv(common.EnvDefaultSuperuserNickname)
	if superUserNickname != "" {
		globalConfig.DefaultSuperUser.Nickname = superUserNickname
	}

	// Meta database
	databaseType := common.GetEnvSmall(common.EnvDBType)
	switch databaseType {
	case "mysql":
		globalConfig.Database.Driver = "mysql"
	case "postgres", "postgresql":
		globalConfig.Database.Driver = "postgres"
	case "":
		// Default
		if globalConfig.Database.Driver == "" {
			globalConfig.Database.Driver = "mysql"
		}
	default:
		return fmt.Errorf("invalid database type: %s", databaseType)
	}

	// Storage
	storageType := common.GetEnvSmall(common.EnvStorageImpl)
	switch storageType {
	case "minio":
		globalConfig.StorageEngine.Type = StorageMinio
	case "s3", "aws_s3":
		globalConfig.StorageEngine.Type = StorageS3
	case "oss":
		globalConfig.StorageEngine.Type = StorageOSS
	case "gcs":
		globalConfig.StorageEngine.Type = StorageGCS
	case "":
		// Default
		if globalConfig.StorageEngine.Type == "" {
			globalConfig.StorageEngine.Type = StorageMinio
		}
	default:
		return fmt.Errorf("invalid storage type: %s", storageType)
	}

	// GCS
	if globalConfig.StorageEngine.Type == StorageGCS {
		if globalConfig.StorageEngine.GCS == nil {
			globalConfig.StorageEngine.GCS = &GCSConfig{}
		}
		cfg := globalConfig.StorageEngine.GCS
		for key, field := range map[string]*string{"GCS_BUCKET": &cfg.Bucket, "GCS_PREFIX_PATH": &cfg.PrefixPath, "GCS_ENDPOINT": &cfg.EndpointURL} {
			if value, ok := os.LookupEnv(key); ok {
				*field = value
			}
		}
	}
	// Deployment templates also accept a bare service name. Keep the
	// configured internal port in that case, never the host-published port.
	if address := strings.TrimSpace(common.GetEnvSmall(common.EnvMinioHost)); address != "" {
		cfg := globalConfig.StorageEngine.Minio
		if cfg == nil {
			return fmt.Errorf("Minio config not found")
		}
		address = minioEndpoint(address, cfg.Host)
		host, port, err := net.SplitHostPort(address)
		num, parseErr := strconv.ParseUint(port, 10, 16)
		if err != nil || host == "" || strings.ContainsAny(host, " /?#@") || parseErr != nil || num == 0 {
			return fmt.Errorf("invalid MINIO_HOST")
		}
		cfg.Host = address
	}

	minioRegion := common.GetEnvSmall(common.EnvMinioRegion)
	if minioRegion != "" {
		if globalConfig.StorageEngine.Minio == nil {
			return fmt.Errorf("Minio config not found")
		}
		globalConfig.StorageEngine.Minio.Region = minioRegion
	}

	// Language
	if globalConfig.Language == "" {
		globalConfig.Language = GetLanguage()
	}

	return nil
}

func FromConfigFile(configPath string) error {
	v := viper.New()
	v.SetDefault("authentication.enable_register", true)
	v.SetDefault("clickhouse.enabled", false)
	v.SetDefault("clickhouse.host", "localhost")
	v.SetDefault("clickhouse.port", 9900)
	v.SetDefault("clickhouse.database", "multirag")
	v.SetDefault("clickhouse.user", "multirag")
	v.SetDefault("clickhouse.password", "")
	v.SetDefault("clickhouse.secure", false)
	v.SetDefault("ingestor.mq_type", "")
	v.SetDefault("otel.enabled", false)
	v.SetDefault("otel.host", "localhost")
	v.SetDefault("otel.port", 4318)
	v.SetDefault("otel.sample_ratio", 1.0)
	v.SetDefault("otel.secure", false)
	v.SetDefault("otel.stdout", false)
	v.SetDefault("file_syncer.max_concurrent_syncs", 4)
	v.SetDefault("file_syncer.sync_interval", 3)
	v.SetDefault("general.heartbeat_interval", 3)

	// Set configuration file path
	if configPath != "" {
		v.SetConfigFile(configPath)
	} else {
		// Try to load service_conf.yaml from conf directory first
		v.SetConfigName("service_conf")
		v.SetConfigType("yaml")
		v.AddConfigPath("./configs")
		v.AddConfigPath(".")
		v.AddConfigPath("/etc/multirag/")
	}

	// Read environment variables
	v.SetEnvPrefix("MultiRAG")
	v.SetEnvKeyReplacer(strings.NewReplacer(".", "_"))
	v.AutomaticEnv()

	// Read configuration file
	if err := v.ReadInConfig(); err != nil {
		var missing viper.ConfigFileNotFoundError
		if !errors.As(err, &missing) {
			return fmt.Errorf("read config file error: %w", err)
		}
		if zapLogger != nil {
			zapLogger.Info("Config file not found, using environment variables only")
		}
	}

	// Save viper instance
	globalViper = v

	// Unmarshal configuration to globalConfig
	// Note: This will only unmarshal fields that match the Config struct
	var cfg Config
	if err := v.Unmarshal(&cfg); err != nil {
		return fmt.Errorf("unmarshal config error: %w", err)
	}

	// Read integer seconds explicitly. Viper otherwise interprets a numeric
	// duration as nanoseconds and silently coerces malformed inputs.
	seconds, err := strconv.ParseInt(strings.TrimSpace(v.GetString("general.heartbeat_interval")), 10, 64)
	if err != nil || seconds <= 0 || seconds > math.MaxInt64/int64(time.Second) {
		return fmt.Errorf("general.heartbeat_interval must be a positive number of whole seconds within the supported duration")
	}
	cfg.General.HeartbeatInterval = time.Duration(seconds) * time.Second

	if cfg.Ingestor.MQType != "" && cfg.Ingestor.MQType != "nats" {
		return fmt.Errorf("unsupported ingestor.mq_type, expected nats")
	}
	if cfg.OTel.Port < 1 || cfg.OTel.Port > 65535 || !validServiceHost(cfg.OTel.Host) {
		return fmt.Errorf("invalid otel host or port")
	}
	if ratio := cfg.OTel.SampleRatio; math.IsNaN(ratio) || ratio < 0 || ratio > 1 {
		return fmt.Errorf("otel.sample_ratio must be between 0 and 1")
	}
	globalConfig = &cfg

	// Set default values for admin configuration if not configured
	if globalConfig.Admin.Host == "" {
		globalConfig.Admin.Host = "127.0.0.1"
	}
	if globalConfig.Admin.Port == 0 {
		globalConfig.Admin.Port = 9383
	} else {
		globalConfig.Admin.Port += 2
	}

	globalConfig.RegisterEnabled = 0
	if globalConfig.Authentication.EnableRegister {
		globalConfig.RegisterEnabled = 1
	}
	if globalConfig.Server.SecretKey == "" {
		globalConfig.Server.SecretKey = v.GetString("general.secret_key")
	}
	if globalConfig.Server.SecretKey == "" {
		globalConfig.Server.SecretKey = v.GetString("multirag.secret_key")
	}
	for _, name := range []string{common.EnvMultiRAGSecretKey, "MULTIRAG_MULTIRAG__SECRET_KEY"} {
		if value, ok := os.LookupEnv(name); ok && (len(value) >= 32 || name == "MULTIRAG_MULTIRAG__SECRET_KEY") {
			globalConfig.Server.SecretKey = value
		}
	}
	for _, name := range []string{common.EnvRegisterEnabled, common.EnvDisablePasswordLogin} {
		if value, ok := os.LookupEnv(name); ok {
			enabled, err := parseAuthSwitch(value)
			if err != nil {
				return fmt.Errorf("invalid authentication switch: %s", name)
			}
			if name == common.EnvRegisterEnabled {
				globalConfig.Authentication.EnableRegister = enabled
				globalConfig.RegisterEnabled = 0
				if enabled {
					globalConfig.RegisterEnabled = 1
				}
			} else {
				globalConfig.Authentication.DisablePasswordLogin = enabled
			}
		}
	}

	// If we loaded service_conf.yaml, map mysql fields to DatabaseConfig
	if globalConfig != nil && globalConfig.Database.Host == "" {
		// Try to map from mysql section
		if v.IsSet("mysql") {
			mysqlConfig := v.Sub("mysql")
			if mysqlConfig != nil {
				globalConfig.Database.Driver = "mysql"
				globalConfig.Database.Host = mysqlConfig.GetString("host")
				globalConfig.Database.Port = mysqlConfig.GetInt("port")
				globalConfig.Database.Database = mysqlConfig.GetString("name")
				globalConfig.Database.Username = mysqlConfig.GetString("user")
				globalConfig.Database.Password = mysqlConfig.GetString("password")
				globalConfig.Database.Charset = "utf8mb4"
			}
		}
	}

	// PostgreSQL config takes priority over MySQL if present
	if v.IsSet("postgresql") {
		pgConfig := v.Sub("postgresql")
		if pgConfig != nil {
			globalConfig.Database.Driver = "postgres"
			globalConfig.Database.Host = pgConfig.GetString("host")
			globalConfig.Database.Port = pgConfig.GetInt("port")
			globalConfig.Database.Database = pgConfig.GetString("dbname")
			globalConfig.Database.Username = pgConfig.GetString("user")
			globalConfig.Database.Password = pgConfig.GetString("password")
			globalConfig.Database.Schema = "usr_ai"
		}
	}

	// Map multirag section to ServerConfig
	if globalConfig.Server.Host == "" {
		globalConfig.Server.Host = v.GetString("multirag.host")
	}
	// Resolve the shared YAML once. Explicit Go server settings are already
	// final and must not receive the offset used for the Python API port.
	if globalConfig.Server.Port == 0 {
		port := v.GetInt("multirag.http_port")
		if port == 0 {
			port = 9380
		}
		globalConfig.Server.Port = port + 4
	}
	if globalConfig.Server.Mode == "" {
		globalConfig.Server.Mode = v.GetString("general.mode")
		if globalConfig.Server.Mode == "" {
			globalConfig.Server.Mode = "release"
		}
	}

	// Map redis section to RedisConfig
	if globalConfig != nil && globalConfig.Redis.Host != "" {
		if v.IsSet("redis") {
			redisConfig := v.Sub("redis")
			if redisConfig != nil {
				hostStr := redisConfig.GetString("host")
				// Handle host:port format (e.g., "localhost:6379")
				if hostStr == "" {
					return fmt.Errorf("Empty host of redis configuration")
				}

				if idx := strings.LastIndex(hostStr, ":"); idx != -1 {
					globalConfig.Redis.Host = hostStr[:idx]
					if portStr := hostStr[idx+1:]; portStr != "" {
						if port, err := strconv.Atoi(portStr); err == nil {
							globalConfig.Redis.Port = port
						}
					}
				} else {
					return fmt.Errorf("Error address format of redis: %s", hostStr)
				}

				globalConfig.Redis.Password = redisConfig.GetString("password")
				globalConfig.Redis.DB = redisConfig.GetInt("db")
			}
		}
	}

	// Map doc_engine section to DocEngineConfig
	if globalConfig != nil && globalConfig.DocEngine.Type == "" {
		if v.IsSet("doc_engine") {
			docEngineConfig := v.Sub("doc_engine")
			if docEngineConfig != nil {
				globalConfig.DocEngine.Type = EngineType(docEngineConfig.GetString("type"))
			}
		}
		// Load all doc engine configs; Milvus takes priority for type selection
		if v.IsSet("milvus") {
			milvusConfig := v.Sub("milvus")
			if milvusConfig != nil {
				if globalConfig.DocEngine.Type == "" {
					globalConfig.DocEngine.Type = EngineMilvus
				}
				if globalConfig.DocEngine.Milvus == nil {
					globalConfig.DocEngine.Milvus = &MilvusConfig{
						Hosts:    milvusConfig.GetString("hosts"),
						Username: milvusConfig.GetString("username"),
						Password: milvusConfig.GetString("password"),
						DBName:   milvusConfig.GetString("db_name"),
						Token:    milvusConfig.GetString("token"),
					}
				}
			}
		}
		if v.IsSet("es") {
			esConfig := v.Sub("es")
			if esConfig != nil {
				if globalConfig.DocEngine.Type == "" {
					globalConfig.DocEngine.Type = EngineElasticsearch
				}
				if globalConfig.DocEngine.ES == nil {
					globalConfig.DocEngine.ES = &ElasticsearchConfig{
						Hosts:    esConfig.GetString("hosts"),
						CACerts:  esConfig.GetString("ca_certs"),
						Username: esConfig.GetString("username"),
						Password: esConfig.GetString("password"),
					}
				}
			}
		}
		if v.IsSet("infinity") {
			infConfig := v.Sub("infinity")
			if infConfig != nil {
				if globalConfig.DocEngine.Type == "" {
					globalConfig.DocEngine.Type = EngineInfinity
				}
				if globalConfig.DocEngine.Infinity == nil {
					globalConfig.DocEngine.Infinity = &InfinityConfig{
						URI:          infConfig.GetString("uri"),
						PostgresPort: infConfig.GetInt("postgres_port"),
						DBName:       infConfig.GetString("db_name"),
					}
				}
			}
		}
	}

	if globalConfig != nil {
		// Also check legacy es section for backward compatibility
		if v.IsSet("minio") {
			minioConfig := v.Sub("minio")
			if minioConfig != nil {
				if globalConfig.StorageEngine.Minio == nil {
					globalConfig.StorageEngine.Minio = &MinioConfig{
						Host:       minioConfig.GetString("host"),
						User:       minioConfig.GetString("user"),
						Password:   minioConfig.GetString("password"),
						Secure:     minioConfig.GetBool("secure"),
						PrefixPath: minioConfig.GetString("prefix_path"),
						Verify:     minioConfig.GetBool("verify"),
						Region:     minioConfig.GetString("region"),
						Bucket:     minioConfig.GetString("bucket"),
					}
				}
			}
		}

		if v.IsSet("gcs") {
			gcsConfig := v.Sub("gcs")
			if gcsConfig != nil {
				if globalConfig.StorageEngine.GCS == nil {
					globalConfig.StorageEngine.GCS = &GCSConfig{
						Bucket:      gcsConfig.GetString("bucket"),
						PrefixPath:  gcsConfig.GetString("prefix_path"),
						EndpointURL: gcsConfig.GetString("endpoint_url"),
					}
				}
			}
		}

		if v.IsSet("minio_0") {
			minioConfig := v.Sub("minio_0")
			if minioConfig != nil {
				if globalConfig.StorageEngine.Minio == nil {
					globalConfig.StorageEngine.Minio = &MinioConfig{
						Host:       minioConfig.GetString("host"),
						User:       minioConfig.GetString("user"),
						Password:   minioConfig.GetString("password"),
						Secure:     minioConfig.GetBool("secure"),
						PrefixPath: minioConfig.GetString("prefix_path"),
						Verify:     minioConfig.GetBool("verify"),
						Region:     minioConfig.GetString("region"),
						Bucket:     minioConfig.GetString("bucket"),
					}
				}
			}
		}

		if v.IsSet("s3") {
			s3Config := v.Sub("s3")
			if s3Config != nil {
				if globalConfig.StorageEngine.S3 == nil {
					globalConfig.StorageEngine.S3 = &S3Config{
						AccessKey:       s3Config.GetString("access_key"),
						SecretKey:       s3Config.GetString("secret_key"),
						Region:          s3Config.GetString("region_name"),
						Bucket:          s3Config.GetString("bucket"),
						PrefixPath:      s3Config.GetString("prefix_path"),
						EndpointURL:     s3Config.GetString("endpoint_url"),
						AddressingStyle: s3Config.GetString("addressing_style"),
						SessionToken:    s3Config.GetString("session_token"),
					}
					if globalConfig.StorageEngine.S3.Region == "" {
						globalConfig.StorageEngine.S3.Region = s3Config.GetString("region")
					}
				}
			}
		}

		if v.IsSet("oss") {
			ossConfig := v.Sub("oss")
			if ossConfig != nil {
				if globalConfig.StorageEngine.OSS == nil {
					globalConfig.StorageEngine.OSS = &OSSConfig{
						AccessKey:        ossConfig.GetString("access_key"),
						SecretKey:        ossConfig.GetString("secret_key"),
						EndpointURL:      ossConfig.GetString("endpoint_url"),
						Region:           ossConfig.GetString("region"),
						Bucket:           ossConfig.GetString("bucket"),
						PrefixPath:       ossConfig.GetString("prefix_path"),
						SignatureVersion: ossConfig.GetString("signature_version"),
						AddressingStyle:  ossConfig.GetString("addressing_style"),
					}
				}
			}
		}
	}

	// Map user_default_llm section to UserDefaultLLMConfig
	if v.IsSet("user_default_llm") {
		userDefaultLLMConfig := v.Sub("user_default_llm")
		if userDefaultLLMConfig != nil {
			if defaultModels := userDefaultLLMConfig.Sub("default_models"); defaultModels != nil {
				globalConfig.UserDefaultLLM.DefaultModels.ChatModel = ModelConfig{
					Name:    defaultModels.GetString("chat_model.name"),
					APIKey:  defaultModels.GetString("chat_model.api_key"),
					BaseURL: defaultModels.GetString("chat_model.base_url"),
					Factory: defaultModels.GetString("chat_model.factory"),
				}
				globalConfig.UserDefaultLLM.DefaultModels.EmbeddingModel = ModelConfig{
					Name:    defaultModels.GetString("embedding_model.name"),
					APIKey:  defaultModels.GetString("embedding_model.api_key"),
					BaseURL: defaultModels.GetString("embedding_model.base_url"),
					Factory: defaultModels.GetString("embedding_model.factory"),
				}
				globalConfig.UserDefaultLLM.DefaultModels.RerankModel = ModelConfig{
					Name:    defaultModels.GetString("rerank_model.name"),
					APIKey:  defaultModels.GetString("rerank_model.api_key"),
					BaseURL: defaultModels.GetString("rerank_model.base_url"),
					Factory: defaultModels.GetString("rerank_model.factory"),
				}
				globalConfig.UserDefaultLLM.DefaultModels.ASRModel = ModelConfig{
					Name:    defaultModels.GetString("asr_model.name"),
					APIKey:  defaultModels.GetString("asr_model.api_key"),
					BaseURL: defaultModels.GetString("asr_model.base_url"),
					Factory: defaultModels.GetString("asr_model.factory"),
				}
				globalConfig.UserDefaultLLM.DefaultModels.Image2TextModel = ModelConfig{
					Name:    defaultModels.GetString("image2text_model.name"),
					APIKey:  defaultModels.GetString("image2text_model.api_key"),
					BaseURL: defaultModels.GetString("image2text_model.base_url"),
					Factory: defaultModels.GetString("image2text_model.factory"),
				}
			}
		}
	}

	return nil
}

// Get get global configuration
func GetConfig() *Config {
	return globalConfig
}

// GetAdminConfig gets the admin server configuration
func GetAdminConfig() *AdminConfig {
	if globalConfig == nil {
		return nil
	}
	return &globalConfig.Admin
}

// SetLogger sets the logger instance
func SetLogger(l *zap.Logger) {
	zapLogger = l
}

func GetAllConfigs() []map[string]interface{} {
	return allConfigs
}

// PrintAll reports loaded sections without exposing provider keys, URLs or passwords.
func PrintAll() {
	if globalViper == nil {
		zapLogger.Info("Configuration not initialized")
		return
	}
	sections := make([]string, 0)
	for section := range globalViper.AllSettings() {
		sections = append(sections, section)
	}
	slices.Sort(sections)
	zapLogger.Info("Configuration loaded", zap.Strings("sections", sections), zap.String("level", common.GetLogLevel()))
}

// parseHostPort parses host:port string and returns host and port
func parseHostPort(hostPort string) (string, int) {
	if hostPort == "" {
		return "", 0
	}

	// Handle URL format like http://host:port
	if strings.Contains(hostPort, "://") {
		u, err := url.Parse(hostPort)
		if err == nil {
			hostPort = u.Host
		}
	}

	// Split host:port
	parts := strings.Split(hostPort, ":")
	host := parts[0]
	port := 0
	if len(parts) > 1 {
		port, _ = strconv.Atoi(parts[1])
	}
	return host, port
}

// getString gets string value from map
func getString(m map[string]interface{}, key string) string {
	if v, ok := m[key].(string); ok {
		return v
	}
	return ""
}

// getInt gets int value from map
func getInt(m map[string]interface{}, key string) int {
	if v, ok := m[key].(int); ok {
		return v
	}
	if v, ok := m[key].(float64); ok {
		return int(v)
	}
	return 0
}

func GetLanguage() string {
	lang := common.GetEnv(common.EnvLang)
	if lang == "" {
		lang = common.GetEnv(common.EnvLanguage)
	}

	lang = strings.ToLower(lang)

	if strings.Contains(lang, "zh_") ||
		strings.Contains(lang, "zh-") ||
		strings.HasPrefix(lang, "zh") {
		return "Chinese"
	}

	return "English"
}

func parseAuthSwitch(value string) (bool, error) {
	switch strings.ToLower(strings.TrimSpace(value)) {
	case "1", "true", "yes", "on":
		return true, nil
	case "0", "false", "no", "off":
		return false, nil
	default:
		return false, fmt.Errorf("invalid boolean")
	}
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
