package admin

import (
	"sync"
	"testing"
	"time"

	"multirag/internal/common"
)

func TestHeartbeatServiceStatusBoundary(t *testing.T) {
	now := time.Now()
	for _, tc := range []struct {
		name string
		last time.Time
		want string
	}{
		{"zero", time.Time{}, "timeout"},
		{"future", now.Add(time.Nanosecond), "timeout"},
		{"fresh", now, "alive"},
		{"before deadline", now.Add(-heartbeatTimeout + time.Nanosecond), "alive"},
		{"at deadline", now.Add(-heartbeatTimeout), "timeout"},
		{"after deadline", now.Add(-heartbeatTimeout - time.Nanosecond), "timeout"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := heartbeatServiceStatus(tc.last, now); got != tc.want {
				t.Fatalf("status=%s, want %s", got, tc.want)
			}
		})
	}
}

func TestHeartbeatReceiptTimeAndRecovery(t *testing.T) {
	previous := GlobalServerStore
	store := &ServerStore{servers: make(map[string]*common.BaseMessage)}
	GlobalServerStore = store
	t.Cleanup(func() { GlobalServerStore = previous })
	svc := &Service{}
	for _, timestamp := range []time.Time{{}, time.Now().Add(24 * time.Hour), time.Now().Add(-24 * time.Hour)} {
		before := time.Now()
		message := &common.BaseMessage{ServerName: "worker", ServerType: common.ServerTypeWorker, Host: "localhost", Port: 99, Timestamp: timestamp}
		if code, _ := svc.HandleHeartbeat(message); code != common.CodeLicenseValid {
			t.Fatal(code)
		}
		status, ok := store.GetServerInfo("worker")
		if !ok || status.Timestamp.Before(before) || status.Timestamp.After(time.Now()) || message.Timestamp != timestamp {
			t.Fatalf("receipt time or caller message changed: %+v, %+v", status, message)
		}
		// Readers and the original sender cannot change the stored snapshot.
		message.ServerName = "changed"
		status.Timestamp = time.Time{}
		store.ListInfos()[0].ServerName = "changed"
		store.ListInfosByType(common.ServerTypeWorker)[0].Host = "changed"
		assertHeartbeatList(t, svc, "alive")

		store.mu.Lock()
		store.servers["worker"].Timestamp = time.Now().Add(-heartbeatTimeout)
		store.mu.Unlock()
		assertHeartbeatList(t, svc, "timeout")
		// The timed-out entry stays visible and a new heartbeat revives it.
		svc.HandleHeartbeat(&common.BaseMessage{ServerName: "worker", ServerType: common.ServerTypeWorker, Host: "localhost", Port: 99})
		assertHeartbeatList(t, svc, "alive")
	}
}

func assertHeartbeatList(t *testing.T, svc *Service, want string) {
	t.Helper()
	services, err := svc.ListServices(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	for _, item := range services {
		if item["name"] == "worker" {
			if item["status"] != want || item["host"] != "localhost" || item["port"] != 99 || item["service_type"] != common.ServerTypeWorker {
				t.Fatalf("unexpected heartbeat service: %v", item)
			}
			return
		}
	}
	t.Fatal("heartbeat service disappeared")
}

func TestHeartbeatConcurrentReportsAndReads(t *testing.T) {
	previous := GlobalServerStore
	store := &ServerStore{servers: make(map[string]*common.BaseMessage)}
	GlobalServerStore = store
	t.Cleanup(func() { GlobalServerStore = previous })
	svc := &Service{}
	var workers sync.WaitGroup
	for range 8 {
		workers.Go(func() {
			for range 100 {
				svc.HandleHeartbeat(&common.BaseMessage{ServerName: "worker", ServerType: common.ServerTypeWorker})
				store.GetServerInfo("worker")
				store.ListInfos()
				store.ListInfosByType(common.ServerTypeWorker)
				svc.ListServices(t.Context())
			}
		})
	}
	workers.Wait()
	store.CleanupStaleStatuses(time.Hour)
	if _, ok := store.GetServerInfo("worker"); !ok {
		t.Fatal("fresh heartbeat was cleaned up")
	}
	store.RemoveStatus("worker")
	if _, ok := store.GetServerInfo("worker"); ok {
		t.Fatal("removed heartbeat remained")
	}
}

func TestSyncerHeartbeatIsDistinctFromIngestion(t *testing.T) {
	store := &ServerStore{servers: make(map[string]*common.BaseMessage)}
	store.UpdateServerInfo("poller", &common.BaseMessage{ServerName: "poller", ServerType: common.ServerTypeFileSyncer})
	if len(store.ListInfosByType(common.ServerTypeFileSyncer)) != 1 || len(store.ListInfosByType(common.ServerTypeWorker)) != 0 {
		t.Fatal("unexpected syncer registration")
	}
}

func TestVisibleServiceIDsAndQueueTypes(t *testing.T) {
	configs := []map[string]any{
		{"service_type": "multirag_server", "id": 0},
		{"service_type": "message_queue", "name": "nats", "id": 1, "password": "private"},
		{"service_type": "task_executor", "id": 2},
		{"service_type": "message_queue", "name": "other", "id": 3},
	}
	visible := visibleServiceConfigs(configs)
	if len(visible) != 2 || visible[0]["id"] != 0 || visible[1]["id"] != 1 || configs[1]["id"] != 1 || publicServiceConfig(visible[0])["password"] != nil {
		t.Fatal(visible)
	}
	for _, row := range visible {
		detail, err := (&Service{}).GetServiceDetails(t.Context(), row)
		if row["name"] == "nats" && detail["message"] != "Message queue engine not initialized" {
			t.Fatalf("missing queue diagnostic: %v", detail)
		}
		if err != nil || detail["status"] != "unknown" || detail["service_name"] != row["name"] {
			t.Fatal(detail, err)
		}
	}
}

func TestCacheIsSeparateFromQueueAndWorkerHeartbeats(t *testing.T) {
	raw := []map[string]any{
		{"service_type": "cache", "name": "redis", "extra": map[string]any{"database": 2, "password": "private"}},
		{"service_type": "ingestor", "name": "ingestor"},
		{"service_type": "message_queue", "name": "nats"},
	}
	rows := visibleServiceConfigs(raw)
	if len(rows) != 2 || rows[0]["name"] != "redis" || rows[1]["name"] != "nats" {
		t.Fatal("static inventory must not duplicate worker heartbeats")
	}
	if extra := publicServiceConfig(rows[0])["extra"].(map[string]any); len(extra) != 1 || extra["database"] != 2 {
		t.Fatal("cache exposed private configuration")
	}
	service := &Service{}
	result, err := service.GetServiceDetails(t.Context(), rows[0])
	if err != nil || result["service_name"] != "redis" || result["status"] != "timeout" || result["error"] != "Redis client not initialized" {
		t.Errorf("missing Redis diagnostic: %v %v", result, err)
	}
	legacy, err := service.GetServiceDetails(t.Context(), map[string]any{"service_type": "message_queue", "name": "redis"})
	if err != nil || legacy["status"] != "unknown" {
		t.Fatalf("old Redis queue probe still active: %v %v", legacy, err)
	}
}
