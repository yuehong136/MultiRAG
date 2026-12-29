package config

import (
	"errors"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	"multirag/internal/common"

	"github.com/spf13/viper"
)

// Load resolves one complete snapshot. Each invocation uses an independent
// reader so missing options cannot pick up values from an earlier file.
func Load(path string) (*Snapshot, error) {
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
	v.SetDefault("ingestor.compiler_pool_size", 0)
	v.SetDefault("otel.enabled", false)
	v.SetDefault("otel.host", "localhost")
	v.SetDefault("otel.port", 4318)
	v.SetDefault("otel.sample_ratio", 1.0)
	v.SetDefault("otel.secure", false)
	v.SetDefault("otel.stdout", false)
	v.SetDefault("file_syncer.max_concurrent_syncs", 4)
	v.SetDefault("file_syncer.sync_interval", 3)
	v.SetDefault("general.heartbeat_interval", DefaultHeartbeatInterval.String())
	v.SetDefault("general.language", "en")
	if path != "" {
		v.SetConfigFile(path)
	} else {
		v.SetConfigName("service_conf")
		v.SetConfigType("yaml")
		v.AddConfigPath("./configs")
		v.AddConfigPath(".")
		v.AddConfigPath("/etc/multirag/")
	}
	v.SetEnvPrefix("MULTIRAG")
	v.SetEnvKeyReplacer(strings.NewReplacer(".", "_"))
	v.AutomaticEnv()
	if err := v.ReadInConfig(); err != nil {
		var missing viper.ConfigFileNotFoundError
		if path != "" || !errors.As(err, &missing) {
			return nil, fmt.Errorf("read configuration: %w", err)
		}
		common.Info("Config file not found, using environment variables only")
	}
	var values Settings
	if err := v.Unmarshal(&values); err != nil {
		return nil, fmt.Errorf("invalid configuration field type")
	}
	interval, err := time.ParseDuration(strings.TrimSpace(v.GetString("general.heartbeat_interval")))
	if err != nil || interval <= 0 {
		return nil, fmt.Errorf("general.heartbeat_interval must be a positive duration with a unit, such as 3s")
	}
	values.General.HeartbeatInterval = interval
	pool, err := strconv.Atoi(strings.TrimSpace(v.GetString("ingestor.compiler_pool_size")))
	if err != nil {
		return nil, fmt.Errorf("ingestor.compiler_pool_size must be an integer")
	}
	values.Ingestor.CompilerPoolSize = pool
	for _, resolve := range []func(*viper.Viper) error{values.resolveAPI, values.Database.resolve, values.DocEngine.resolve, values.StorageEngine.resolve} {
		if err := resolve(v); err != nil {
			return nil, err
		}
	}
	if err := values.Redis.resolve(); err != nil {
		return nil, err
	}
	if err := values.validate(); err != nil {
		return nil, err
	}
	result := &Snapshot{values: &values, sharedHost: v.GetString("multirag.host"), sharedPort: v.GetInt("multirag.http_port")}
	for section := range v.AllSettings() {
		result.sections = append(result.sections, section)
	}
	slices.Sort(result.sections)
	return result, nil
}

func (v *Settings) validate() error {
	if err := v.Ingestor.validate(); err != nil {
		return err
	}
	if err := v.OTel.validate(); err != nil {
		return err
	}
	if v.Server.Port < 1 || v.Server.Port > 65535 {
		return fmt.Errorf("invalid API port")
	}
	if v.Admin.Port < 1 || v.Admin.Port > 65535 {
		return fmt.Errorf("invalid admin port")
	}
	return nil
}

// Explicitly nested service settings take precedence over shared top-level sections.
func readSection[T any](v *viper.Viper, name string, target **T) error {
	if *target != nil || !v.IsSet(name) {
		return nil
	}
	var value T
	if err := v.UnmarshalKey(name, &value); err != nil {
		return fmt.Errorf("invalid %s section", name)
	}
	*target = &value
	return nil
}
