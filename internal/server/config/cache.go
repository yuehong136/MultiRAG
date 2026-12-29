package config

import (
	"fmt"
	"net"
	"strconv"

	"multirag/internal/common"
)

// RedisConfig Redis configuration
type RedisConfig struct {
	Host     string `mapstructure:"host"`
	Port     int    `mapstructure:"port"`
	Password string `mapstructure:"password"`
	DB       int    `mapstructure:"db"`
}

func (cfg *RedisConfig) resolve() error {
	if cfg.Host == "" {
		return nil
	}
	if host, port, err := net.SplitHostPort(cfg.Host); err == nil {
		n, err := strconv.ParseUint(port, 10, 16)
		if err != nil || n == 0 || host == "" {
			return fmt.Errorf("invalid redis.host or port")
		}
		cfg.Host, cfg.Port = host, int(n)
	} else if cfg.Port < 1 || cfg.Port > 65535 {
		return fmt.Errorf("invalid redis.host or port")
	}
	if !common.ValidServiceHost(cfg.Host) {
		return fmt.Errorf("invalid redis.host")
	}
	return nil
}
