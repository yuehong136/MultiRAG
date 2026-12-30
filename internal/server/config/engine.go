package config

import (
	"fmt"
	"strings"

	"multirag/internal/common"

	"github.com/spf13/viper"
)

// DocEngineConfig document engine configuration
type DocEngineConfig struct {
	Type     EngineType           `mapstructure:"type"`
	ES       *ElasticsearchConfig `mapstructure:"es"`
	Infinity *InfinityConfig      `mapstructure:"infinity"`
	SereneDB *SereneDBConfig      `mapstructure:"serenedb"`
	Milvus   *MilvusConfig        `mapstructure:"milvus"`
}

// EngineType document engine type
type EngineType string

const (
	EngineElasticsearch EngineType = "elasticsearch"
	EngineInfinity      EngineType = "infinity"
	EngineMilvus        EngineType = "milvus"
	EngineSereneDB      EngineType = "serenedb"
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

func (cfg DocEngineConfig) clone() DocEngineConfig {
	cfg.ES = clonePtr(cfg.ES)
	cfg.Infinity = clonePtr(cfg.Infinity)
	cfg.SereneDB = clonePtr(cfg.SereneDB)
	cfg.Milvus = clonePtr(cfg.Milvus)
	return cfg
}

func (cfg *DocEngineConfig) resolve(v *viper.Viper) error {
	if err := readSection(v, "milvus", &cfg.Milvus); err != nil {
		return err
	}
	if err := readSection(v, "es", &cfg.ES); err != nil {
		return err
	}
	if err := readSection(v, "infinity", &cfg.Infinity); err != nil {
		return err
	}
	if engine := common.GetEnvSmall(common.EnvDocEngine); engine != "" {
		cfg.Type = EngineType(engine)
	}
	if cfg.Type == "" {
		switch {
		case cfg.Milvus != nil:
			cfg.Type = EngineMilvus
		case cfg.ES != nil:
			cfg.Type = EngineElasticsearch
		case cfg.Infinity != nil:
			cfg.Type = EngineInfinity
		default:
			cfg.Type = EngineMilvus
		}
	}
	cfg.Type = EngineType(strings.ToLower(string(cfg.Type)))
	switch cfg.Type {
	case EngineSereneDB:
		return cfg.resolveSereneDB(v)
	case EngineElasticsearch, EngineInfinity, EngineMilvus:
		cfg.SereneDB = nil
		return nil
	}
	return fmt.Errorf("invalid document engine")
}
