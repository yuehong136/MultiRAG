package config

import (
	"fmt"
	"math"

	"multirag/internal/common"
)

// OTelConfig controls OTLP/HTTP tracing for the Go API and admin servers.
type OTelConfig struct {
	Enabled     bool    `mapstructure:"enabled"`
	Host        string  `mapstructure:"host"`
	Port        int     `mapstructure:"port"`
	SampleRatio float64 `mapstructure:"sample_ratio"`
	Secure      bool    `mapstructure:"secure"`
	Stdout      bool    `mapstructure:"stdout"`
}

func (otel OTelConfig) validate() error {
	if otel.Port < 1 || otel.Port > 65535 || !common.ValidServiceHost(otel.Host) {
		return fmt.Errorf("invalid otel host or port")
	}
	if ratio := otel.SampleRatio; math.IsNaN(ratio) || ratio < 0 || ratio > 1 {
		return fmt.Errorf("otel.sample_ratio must be between 0 and 1")
	}
	return nil
}
