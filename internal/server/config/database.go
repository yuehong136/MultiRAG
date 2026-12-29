package config

import (
	"fmt"
	"strings"

	"multirag/internal/common"

	"github.com/spf13/viper"
)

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

// Driver and connection parameters must always come from the same backend.
func (cfg *DatabaseConfig) resolve(v *viper.Viper) error {
	driver := common.GetEnvSmall(common.EnvDBType)
	if driver == "" {
		switch {
		case cfg.Driver != "":
			driver = strings.ToLower(cfg.Driver)
		case v.IsSet("postgresql"):
			driver = "postgres"
		default:
			driver = "mysql"
		}
	}
	if driver == "postgresql" {
		driver = "postgres"
	}
	if driver != "postgres" && driver != "mysql" {
		return fmt.Errorf("invalid database type")
	}
	if cfg.Host != "" && (cfg.Driver == "" || strings.EqualFold(cfg.Driver, driver) || (driver == "postgres" && strings.EqualFold(cfg.Driver, "postgresql"))) {
		cfg.Driver = driver
		return nil
	}
	key := "mysql"
	if driver == "postgres" {
		key = "postgresql"
	}
	if !v.IsSet(key) && (cfg.Host != "" || v.IsSet("mysql") || v.IsSet("postgresql")) {
		return fmt.Errorf("missing %s database section", key)
	}
	if !v.IsSet(key) {
		cfg.Driver = driver
		return nil
	}
	*cfg = DatabaseConfig{Driver: driver, Host: v.GetString(key + ".host"), Port: v.GetInt(key + ".port"), Username: v.GetString(key + ".user"), Password: v.GetString(key + ".password")}
	if driver == "postgres" {
		cfg.Database = v.GetString("postgresql.dbname")
		cfg.Schema = "usr_ai"
	} else {
		cfg.Database = v.GetString("mysql.name")
		cfg.Charset = "utf8mb4"
	}
	return nil
}
