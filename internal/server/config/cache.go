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
	if cfg.DB < 0 {
		return fmt.Errorf("redis.db must be nonnegative")
	}
	if cfg.Host == "" {
		if cfg.Port != 0 {
			return fmt.Errorf("redis.host required when a port is set")
		}
		return nil
	}
	if host, port, err := net.SplitHostPort(cfg.Host); err == nil {
		if cfg.Host[0] == '[' && net.ParseIP(host) == nil {
			return fmt.Errorf("invalid bracketed redis.host")
		}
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
