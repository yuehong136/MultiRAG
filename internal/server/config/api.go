package config

import (
	"fmt"
	"net/mail"
	"os"
	"slices"
	"strings"
	"time"

	"multirag/internal/common"

	"github.com/spf13/viper"
)

// AuthenticationConfig controls local password login and registration.
type AuthenticationConfig struct {
	DisablePasswordLogin    bool     `mapstructure:"disable_password_login"`
	EnableRegister          bool     `mapstructure:"enable_register"`
	PasswordRecoveryOrigins []string `mapstructure:"password_recovery_origins"`
}

const DefaultHeartbeatInterval = 3 * time.Second

// GeneralConfig holds the resolved intervals used by running services.
type GeneralConfig struct {
	HeartbeatInterval time.Duration `mapstructure:"-"`
	Language          string        `mapstructure:"language"`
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

// APIServerConfig server configuration
type APIServerConfig struct {
	Host      string `mapstructure:"host"`
	SecretKey string `mapstructure:"secret_key"`
	Mode      string `mapstructure:"mode"` // debug, release
	Port      int    `mapstructure:"port"`
}

type FileSyncerConfig struct {
	MaxConcurrentSyncs int `mapstructure:"max_concurrent_syncs"`
	SyncInterval       int `mapstructure:"sync_interval"`
}

func (a AuthenticationConfig) clone() AuthenticationConfig {
	a.PasswordRecoveryOrigins = slices.Clone(a.PasswordRecoveryOrigins)
	return a
}

func (cfg *Settings) resolveAPI(v *viper.Viper) error {
	if cfg.Admin.Host == "" {
		cfg.Admin.Host = "127.0.0.1"
	}
	if cfg.Admin.Port == 0 {
		cfg.Admin.Port = 9383
	} else {
		cfg.Admin.Port += 2
	}
	api := &cfg.Server
	if api.Host == "" {
		api.Host = v.GetString("multirag.host")
	}
	// Only the shared service port needs the Go API offset.
	if api.Port == 0 {
		port := v.GetInt("multirag.http_port")
		if port == 0 {
			port = 9380
		}
		api.Port = port + 4
	}
	if api.Mode == "" {
		api.Mode = v.GetString("general.mode")
	}
	if api.Mode == "" {
		api.Mode = "release"
	}
	if api.SecretKey == "" {
		api.SecretKey = v.GetString("general.secret_key")
	}
	if api.SecretKey == "" {
		api.SecretKey = v.GetString("multirag.secret_key")
	}
	for _, name := range []string{common.EnvMultiRAGSecretKey, "MULTIRAG_MULTIRAG__SECRET_KEY"} {
		if value, ok := os.LookupEnv(name); ok && (len(value) >= 32 || name == "MULTIRAG_MULTIRAG__SECRET_KEY") {
			api.SecretKey = value
		}
	}
	if _, set := os.LookupEnv("REGISTER_ENABLED"); set {
		return fmt.Errorf("REGISTER_ENABLED has been removed. Set ENABLE_REGISTER instead")
	}
	for _, name := range []string{common.EnvEnableRegister, common.EnvDisablePasswordLogin} {
		if value, ok := os.LookupEnv(name); ok {
			enabled, err := parseAuthSwitch(value)
			if err != nil {
				return fmt.Errorf("invalid authentication switch: %s", name)
			}
			if name == common.EnvEnableRegister {
				cfg.Authentication.EnableRegister = enabled
			} else {
				cfg.Authentication.DisablePasswordLogin = enabled
			}
		}
	}
	cfg.General.Language = resolveLanguage(cfg.General.Language)
	if cfg.DefaultSuperUser.Email == "" {
		cfg.DefaultSuperUser.Email = "admin@multirag.com"
	}
	if value := common.GetEnv(common.EnvDefaultSuperuserEmail); value != "" {
		cfg.DefaultSuperUser.Email = value
	}
	if _, err := mail.ParseAddress(cfg.DefaultSuperUser.Email); err != nil {
		return fmt.Errorf("invalid super user email")
	}
	if value := common.GetEnv(common.EnvDefaultSuperuserPassword); value != "" {
		cfg.DefaultSuperUser.Password = value
	}
	if value := common.GetEnv(common.EnvDefaultSuperuserNickname); value != "" {
		cfg.DefaultSuperUser.Nickname = value
	}
	if cfg.DefaultSuperUser.Password == "" {
		cfg.DefaultSuperUser.Password = "admin"
	}
	if cfg.DefaultSuperUser.Nickname == "" {
		cfg.DefaultSuperUser.Nickname = "admin"
	}
	return nil
}

// resolveLanguage resolves the locale once for all accounts registered on this snapshot.
func resolveLanguage(configured string) string {
	locale := common.GetEnv(common.EnvLang)
	if locale == "" {
		locale = common.GetEnv(common.EnvLanguage)
	}
	if locale == "" {
		locale = configured
	}
	if strings.HasPrefix(strings.ToLower(strings.TrimSpace(locale)), "zh") {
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
