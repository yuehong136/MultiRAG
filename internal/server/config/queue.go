package config

import (
	"fmt"
)

type NATSConfig struct {
	Host string `mapstructure:"host"`
	Port int    `mapstructure:"port"`
}

type IngestorConfig struct {
	MQType string `mapstructure:"mq_type"`
}

func (v IngestorConfig) validate() error {
	if v.MQType != "" && v.MQType != "nats" {
		return fmt.Errorf("unsupported ingestor.mq_type, expected nats")
	}
	return nil
}
