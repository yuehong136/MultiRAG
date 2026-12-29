// Package config resolves process configuration without mutating a running server.
package config

import (
	"fmt"
	"maps"
	"slices"

	"multirag/internal/common"
	"multirag/internal/engine/clickhouse"
)

// Settings is the startup input. Overrides run before validation and publication.
type Settings struct {
	General          GeneralConfig          `mapstructure:"general"`
	ClickHouse       clickhouse.Config      `mapstructure:"clickhouse"`
	OTel             OTelConfig             `mapstructure:"otel"`
	SMTP             common.SMTPConfig      `mapstructure:"smtp"`
	Authentication   AuthenticationConfig   `mapstructure:"authentication"`
	Server           APIServerConfig        `mapstructure:"server"`
	Database         DatabaseConfig         `mapstructure:"database"`
	Redis            RedisConfig            `mapstructure:"redis"`
	NATS             NATSConfig             `mapstructure:"nats"`
	FileSyncer       FileSyncerConfig       `mapstructure:"file_syncer"`
	Ingestor         IngestorConfig         `mapstructure:"ingestor"`
	Log              LogConfig              `mapstructure:"log"`
	DocEngine        DocEngineConfig        `mapstructure:"doc_engine"`
	StorageEngine    StorageConfig          `mapstructure:"storage_engine"`
	OAuth            map[string]OAuthConfig `mapstructure:"oauth"`
	Admin            AdminConfig            `mapstructure:"admin"`
	UserDefaultLLM   UserDefaultLLMConfig   `mapstructure:"user_default_llm"`
	DefaultSuperUser DefaultSuperUser       `mapstructure:"default_super_user"`
	Language         string                 `mapstructure:"language"`
}

// Snapshot keeps all process sections and the corresponding service inventory
// together. No mutable pointer, slice or map is shared with a reader.
type Snapshot struct {
	values     *Settings
	sections   []string
	sharedHost string
	sharedPort int
}

// Loaded reports whether this snapshot was created by Load or With.
func (s *Snapshot) Loaded() bool { return s != nil && s.values != nil }

func (s *Snapshot) Sections() []string                   { return slices.Clone(s.sections) }
func (s *Snapshot) General() GeneralConfig               { return s.values.General }
func (s *Snapshot) ClickHouse() clickhouse.Config        { return s.values.ClickHouse }
func (s *Snapshot) OTel() OTelConfig                     { return s.values.OTel }
func (s *Snapshot) SMTP() common.SMTPConfig              { return s.values.SMTP }
func (s *Snapshot) Authentication() AuthenticationConfig { return s.values.Authentication.clone() }
func (s *Snapshot) Server() APIServerConfig              { return s.values.Server }
func (s *Snapshot) Database() DatabaseConfig             { return s.values.Database }
func (s *Snapshot) Redis() RedisConfig                   { return s.values.Redis }
func (s *Snapshot) NATS() NATSConfig                     { return s.values.NATS }
func (s *Snapshot) FileSyncer() FileSyncerConfig         { return s.values.FileSyncer }
func (s *Snapshot) Ingestor() IngestorConfig             { return s.values.Ingestor }
func (s *Snapshot) Log() LogConfig                       { return s.values.Log.clone() }
func (s *Snapshot) DocEngine() DocEngineConfig           { return s.values.DocEngine.clone() }
func (s *Snapshot) StorageEngine() StorageConfig         { return s.values.StorageEngine.clone() }
func (s *Snapshot) OAuth() map[string]OAuthConfig        { return maps.Clone(s.values.OAuth) }
func (s *Snapshot) Admin() AdminConfig                   { return s.values.Admin }
func (s *Snapshot) UserDefaultLLM() UserDefaultLLMConfig { return s.values.UserDefaultLLM }
func (s *Snapshot) DefaultSuperUser() DefaultSuperUser   { return s.values.DefaultSuperUser }
func (s *Snapshot) Language() string                     { return s.values.Language }

func (s *Snapshot) RegisterEnabled() int {
	if s.values.Authentication.EnableRegister {
		return 1
	}
	return 0
}

func clonePtr[T any](value *T) *T {
	if value == nil {
		return nil
	}
	copy := *value
	return &copy
}

// With applies startup overrides to a private copy, then revalidates it.
func (s *Snapshot) With(apply func(*Settings)) (*Snapshot, error) {
	if !s.Loaded() || apply == nil {
		return nil, fmt.Errorf("loaded configuration and override are required")
	}
	next := *s
	values := s.values.clone()
	apply(values)
	if err := values.validate(); err != nil {
		return nil, err
	}
	next.values = values.clone()
	return &next, nil
}

func (v Settings) clone() *Settings {
	v.Authentication = v.Authentication.clone()
	v.Log = v.Log.clone()
	v.DocEngine = v.DocEngine.clone()
	v.StorageEngine = v.StorageEngine.clone()
	v.OAuth = maps.Clone(v.OAuth)
	return &v
}
