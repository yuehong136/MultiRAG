package config

import (
	"fmt"
)

type NATSConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"port"`
}

type IngestorConfig struct {
	CompilerPoolSize int    `mapstructure:"compiler_pool_size"`
	MQType           string `mapstructure:"mq_type"`
}

func (v IngestorConfig) validate() error {
	if v.CompilerPoolSize < 0 {
		return fmt.Errorf("ingestor.compiler_pool_size must be nonnegative")
	}
	if v.MQType != "" && v.MQType != "nats" {
		return fmt.Errorf("unsupported ingestor.mq_type, expected nats")
	}
	return nil
}
