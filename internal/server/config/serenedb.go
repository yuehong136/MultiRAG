package config

import (
	"fmt"
	"os"
	"strconv"
	"strings"

	"github.com/spf13/viper"
)

// SereneDBConfig is independent of the relational metadata database.
type SereneDBConfig struct {
	Host     string `mapstructure:"host"`
	Port     int    `mapstructure:"port"`
	User     string `mapstructure:"user"`
	Password string `mapstructure:"password" json:"-" yaml:"-"`
	DBName   string `mapstructure:"db_name"`
	SSLMode  string `mapstructure:"sslmode"`
}

func (cfg *DocEngineConfig) resolveSereneDB(v *viper.Viper) error {
	// The driver consumes the complete DSN. Never mix its fields with section
	// defaults, or include its value in a snapshot or validation error.
	if os.Getenv("SERENEDB_DSN") != "" {
		cfg.SereneDB = &SereneDBConfig{}
		return nil
	}
	if err := readSection(v, "serenedb", &cfg.SereneDB); err != nil {
		return err
	}
	if cfg.SereneDB == nil {
		cfg.SereneDB = &SereneDBConfig{}
	}
	sc := cfg.SereneDB
	for _, opt := range []struct {
		dst            *string
		name, fallback string
	}{
		{&sc.Host, "SERENEDB_HOST", "serenedb"},
		{&sc.User, "SERENEDB_USER", "postgres"},
		{&sc.DBName, "SERENEDB_DBNAME", "postgres"},
		{&sc.SSLMode, "SERENEDB_SSLMODE", "disable"},
	} {
		if s := os.Getenv(opt.name); s != "" {
			*opt.dst = s
		}
		if *opt.dst == "" {
			*opt.dst = opt.fallback
		}
		if strings.TrimSpace(*opt.dst) == "" || strings.ContainsRune(*opt.dst, 0) {
			return fmt.Errorf("invalid %s setting", opt.name)
		}
	}
	if s, ok := os.LookupEnv("SERENEDB_PASSWORD"); ok {
		sc.Password = s
	}
	if s := os.Getenv("SERENEDB_PORT"); s != "" {
		n, err := strconv.Atoi(s)
		if err != nil {
			return fmt.Errorf("invalid SereneDB port")
		}
		sc.Port = n
	} else if sc.Port == 0 && !v.IsSet("serenedb.port") && !v.IsSet("doc_engine.serenedb.port") {
		sc.Port = 7890
	}
	if sc.Port < 1 || sc.Port > 65535 {
		return fmt.Errorf("invalid SereneDB port")
	}
	switch sc.SSLMode {
	case "disable", "require", "verify-ca", "verify-full":
		return nil
	default:
		return fmt.Errorf("invalid SereneDB sslmode")
	}
}
