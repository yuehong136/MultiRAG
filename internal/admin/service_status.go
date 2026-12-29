package admin

import (
	"context"
	"errors"
	"sort"
	"strconv"
	"time"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/clickhouse"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/server"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/storage"
)

// ServiceStatus is the entire public projection. Neither probe errors nor
// arbitrary configuration fields belong in an administrator response.
type ServiceStatus struct {
	Type    string `json:"type"`
	Name    string `json:"name"`
	Host    string `json:"host"`
	Port    int    `json:"port"`
	Status  string `json:"status"`
	Elapsed string `json:"elapsed"`
	Message string `json:"message"`
}

var errServiceNotFound = errors.New("service not found")
var errAmbiguousService = errors.New("ambiguous service name")

func serviceAddress(kind, name, host string, port int) ServiceStatus {
	if !common.ValidServiceHost(host) {
		host = "-"
	}
	if port < 0 || port > 65535 {
		port = 0
	}
	return ServiceStatus{Type: kind, Name: name, Host: host, Port: port}
}

// Select the endpoints from the same resolved snapshot as /admin/configs.
// Process entries come exclusively from received heartbeats.
func serviceTargets(cfg *serverconfig.Snapshot) ([]ServiceStatus, error) {
	configs, err := cfg.Services()
	if err != nil {
		return nil, err
	}
	rows := make([]ServiceStatus, 0, len(configs))
	for _, item := range configs {
		kind, _ := item["service_type"].(string)
		switch kind {
		case "meta_data":
			kind = "database"
		case "retrieval":
			kind = "doc_engine"
		case "file_store":
			kind = "storage_engine"
		case "cache", "message_queue", "tracing", "olap":
		default:
			continue
		}
		name, _ := item["name"].(string)
		host, _ := item["host"].(string)
		port, _ := item["port"].(int)
		rows = append(rows, serviceAddress(kind, name, host, port))
	}
	// Stores without an advertised network endpoint have no configuration
	// row. Include only an installed instance, never a guessed default.
	if store := storage.GetStorageFactory().GetStorage(); store != nil {
		switch store.Type() {
		case "oss", "gcs", "memory":
			rows = append(rows, serviceAddress("storage_engine", store.Type(), "-", 0))
		}
	}
	return rows, nil
}

func (item *ServiceStatus) probe(parent context.Context, cfg *serverconfig.Snapshot) {
	start := time.Now()
	defer func() { item.Elapsed = strconv.FormatInt(time.Since(start).Milliseconds(), 10) }()
	ctx, cancel := context.WithTimeout(parent, 3*time.Second)
	defer cancel()
	item.Status, item.Message = "not connected", "Service is not initialized"
	var ready bool
	switch item.Type {
	case "database":
		if dao.DB == nil {
			return
		}
		db, err := dao.DB.DB()
		if err != nil || db == nil {
			return
		}
		ready = db.PingContext(ctx) == nil
	case "doc_engine":
		doc := engine.Get()
		if doc == nil || string(engine.Type(doc)) != item.Name {
			return
		}
		ready = doc.Ping(ctx) == nil
	case "storage_engine":
		store := storage.GetStorageFactory().GetStorage()
		if store == nil || store.Type() != item.Name {
			return
		}
		if item.Name == "s3" && item.Host == "-" {
			item.Message = "Invalid storage endpoint"
			return
		}
		ready = storage.Readiness(ctx) == nil
	case "cache":
		cache := redisengine.Get()
		if cache == nil || cache.Type() != item.Name {
			return
		}
		ready = cache.Health(ctx)
	case "message_queue":
		queue := engine.GetMessageQueueEngine()
		if queue == nil || queue.Type() != item.Name {
			return
		}
		ready = queue.CheckStatus() == "CONNECTED"
	case "tracing":
		ready = server.TracingAlive(ctx, cfg.OTel())
	case "olap":
		analytics := cfg.ClickHouse()
		if !analytics.ValidEndpoint() {
			item.Message = "Invalid analytics endpoint"
			return
		}
		if clickhouse.GetDriver() == nil && clickhouse.Init(&analytics, ctx) != nil {
			return
		}
		ready = clickhouse.GetDriver().Ping(ctx) == nil
	default:
		return
	}
	if ready && ctx.Err() == nil {
		item.Status, item.Message = "alive", ""
	} else {
		item.Status, item.Message = "timeout", "Service unavailable"
	}
}

func heartbeatInterval(cfg *serverconfig.Snapshot) time.Duration {
	if cfg.Loaded() {
		return cfg.General().HeartbeatInterval
	}
	return serverconfig.DefaultHeartbeatInterval
}

// Compare five missed intervals without overflowing long configured durations.
func heartbeatServiceStatus(receivedAt, now time.Time, interval time.Duration) string {
	if age := now.Sub(receivedAt); !receivedAt.IsZero() && age >= 0 && age/5 < interval {
		return "alive"
	}
	return "timeout"
}

func heartbeatServices(now time.Time, interval time.Duration) []ServiceStatus {
	servers := GlobalServerStore.ListInfos()
	sort.Slice(servers, func(i, j int) bool { return servers[i].ServerName < servers[j].ServerName })
	items := make([]ServiceStatus, 0, len(servers))
	for _, s := range servers {
		if !common.ValidServiceName(s.ServerName) {
			continue
		}
		switch s.ServerType {
		case common.ServerTypeAPI, common.ServerTypeWorker, common.ServerTypeFileSyncer, common.ServerTypeScheduler:
		default:
			continue
		}
		item := serviceAddress(string(s.ServerType), s.ServerName, s.Host, s.Port)
		item.Status = heartbeatServiceStatus(s.Timestamp, now, interval)
		item.Elapsed = strconv.FormatInt(max(0, now.Sub(s.Timestamp).Milliseconds()), 10)
		items = append(items, item)
	}
	return items
}

func serviceInventory(ctx context.Context, kind, name string) ([]ServiceStatus, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	cfg := server.GetConfig()
	targets, err := serviceTargets(cfg)
	if err != nil {
		return nil, err
	}
	result := make([]ServiceStatus, 0, len(targets))
	for _, item := range targets {
		if (kind != "" && item.Type != kind) || (name != "" && item.Name != name) {
			continue
		}
		item.probe(ctx, cfg)
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		result = append(result, item)
	}
	for _, item := range heartbeatServices(time.Now(), heartbeatInterval(cfg)) {
		if (kind == "" || item.Type == kind) && (name == "" || item.Name == name) {
			result = append(result, item)
		}
	}
	return result, nil
}

func (*Service) ListServices(ctx context.Context) ([]ServiceStatus, error) {
	return serviceInventory(ctx, "", "")
}

func (*Service) GetServicesByType(ctx context.Context, kind string) ([]ServiceStatus, error) {
	return serviceInventory(ctx, kind, "")
}

func (*Service) GetService(ctx context.Context, name string) (ServiceStatus, error) {
	if !common.ValidServiceName(name) {
		return ServiceStatus{}, errServiceNotFound
	}
	matches, err := serviceInventory(ctx, "", name)
	if err != nil {
		return ServiceStatus{}, err
	}
	switch len(matches) {
	case 0:
		return ServiceStatus{}, errServiceNotFound
	case 1:
		return matches[0], nil
	default:
		return ServiceStatus{}, errAmbiguousService
	}
}
