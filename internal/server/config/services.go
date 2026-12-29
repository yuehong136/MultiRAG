package config

import (
	"fmt"
	"net"
	"net/url"
	"slices"
	"strconv"
	"strings"

	"multirag/internal/common"
)

// Services constructs new rows in stable order from the resolved settings.
// Use a field allowlist so credentials, arbitrary YAML and probe internals
// cannot escape through the admin API or its logs.
func (s *Snapshot) Services() ([]map[string]any, error) {
	if s == nil || s.values == nil {
		return nil, fmt.Errorf("server configuration not initialized")
	}
	v := s.values
	var rows []map[string]any
	add := func(name, service, host string, port int, extra map[string]any) {
		row := map[string]any{"id": len(rows), "name": name, "service_type": service, "host": "-", "port": "-"}
		if common.ValidServiceHost(host) {
			row["host"] = host
		}
		if port > 0 && port <= 65535 {
			row["port"] = port
		}
		if extra != nil {
			row["extra"] = extra
		}
		rows = append(rows, row)
	}
	if slices.Contains(s.sections, "multirag") {
		add("multirag_0", "multirag_server", s.sharedHost, s.sharedPort, map[string]any{})
	}
	if db := v.Database; db.Host != "" {
		name := db.Driver
		if name == "postgres" {
			name = "postgresql"
		}
		add(name, "meta_data", db.Host, db.Port, map[string]any{"meta_type": name})
	}
	if r := v.Redis; r.Host != "" {
		add("redis", "cache", r.Host, r.Port, map[string]any{"database": r.DB})
	}
	if n := v.NATS; n.Host != "" {
		add("nats", "message_queue", n.Host, n.Port, map[string]any{"mq_type": "nats"})
	}
	if v.Ingestor.MQType != "" {
		rows = append(rows, map[string]any{"id": len(rows), "name": "ingestor", "service_type": "ingestor", "extra": map[string]any{"mq_type": v.Ingestor.MQType}})
	}
	engine := v.DocEngine
	var address string
	switch engine.Type {
	case EngineElasticsearch:
		if engine.ES != nil {
			address = engine.ES.Hosts
		}
	case EngineInfinity:
		if engine.Infinity != nil {
			address = engine.Infinity.URI
		}
	case EngineMilvus:
		if engine.Milvus != nil {
			address = engine.Milvus.Hosts
		}
	}
	if address != "" {
		host, port := serviceAddress(address)
		add(string(engine.Type), "retrieval", host, port, map[string]any{"retrieval_type": string(engine.Type)})
	}
	storage := v.StorageEngine
	switch storage.Type {
	case StorageS3:
		if cfg := storage.S3; cfg != nil {
			host, port := s3ServiceAddress(cfg.EndpointURL)
			add("s3", "file_store", host, port, map[string]any{"store_type": "s3"})
		}
	case StorageMinio:
		if cfg := storage.Minio; cfg != nil {
			host, port := serviceAddress(cfg.Host)
			add("minio", "file_store", host, port, map[string]any{"store_type": "minio", "secure": cfg.Secure, "verify": cfg.Verify})
		}
	}
	if cfg := v.OTel; cfg.Enabled {
		add("jaeger", "tracing", cfg.Host, cfg.Port, nil)
	}
	if cfg := v.ClickHouse; cfg.Enabled {
		if !cfg.ValidEndpoint() {
			cfg.Host, cfg.Port = "-", 0
		}
		add("clickhouse", "olap", cfg.Host, cfg.Port, nil)
	}
	return rows, nil
}

func serviceAddress(address string) (string, int) {
	if strings.Contains(address, "://") {
		u, err := url.Parse(address)
		if err != nil || u.User != nil {
			return "-", 0
		}
		address = u.Host
	}
	host, port, err := net.SplitHostPort(address)
	if err != nil {
		return address, 0
	}
	n, _ := strconv.Atoi(port)
	return host, n
}

// s3ServiceAddress exposes only the network endpoint. An invalid address
// must never surface in the inventory or cause a probe against a default.
func s3ServiceAddress(endpoint string) (string, int) {
	if endpoint == "" {
		return "s3.amazonaws.com", 443
	}
	u, err := url.Parse(endpoint)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.User != nil ||
		!common.ValidServiceHost(u.Hostname()) || strings.HasSuffix(u.Host, ":") || strings.ContainsAny(endpoint, "?#") {
		return "-", 0
	}
	port := 80
	if u.Scheme == "https" {
		port = 443
	}
	if u.Port() != "" {
		port, err = strconv.Atoi(u.Port())
		if err != nil || port < 1 || port > 65535 {
			return "-", 0
		}
	}
	return u.Hostname(), port
}
