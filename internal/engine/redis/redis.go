//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package redis

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math/rand"
	"net"
	"net/netip"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"

	"multirag/internal/common"
	"multirag/internal/server"
	serverconfig "multirag/internal/server/config"
)

var (
	// Lifecycle operations serialize connection setup/teardown; readers only
	// take clientMu long enough to obtain an immutable client snapshot.
	lifecycleMu  sync.Mutex
	clientMu     sync.RWMutex
	globalClient *Client
)

// Client wraps go-redis client with additional utility methods
type Client struct {
	client           *redis.Client
	luaDeleteIfEqual *redis.Script
	luaTokenBucket   *redis.Script
	luaAutoIncrement *redis.Script
	config           *serverconfig.RedisConfig
}

// Message represents a message from Redis Stream
type Message struct {
	consumer  *redis.Client
	queueName string
	groupName string
	msgID     string
	message   map[string]interface{}
}

// Lua scripts
const (
	luaDeleteIfEqualScript = `
		local current_value = redis.call('get', KEYS[1])
		if current_value and current_value == ARGV[1] then
			redis.call('del', KEYS[1])
			return 1
		end
		return 0
	`

	luaTokenBucketScript = `
		local key       = KEYS[1]
		local capacity  = tonumber(ARGV[1])
		local rate      = tonumber(ARGV[2])
		local now       = tonumber(ARGV[3])
		local cost      = tonumber(ARGV[4])

		local data = redis.call("HMGET", key, "tokens", "timestamp")
		local tokens = tonumber(data[1])
		local last_ts = tonumber(data[2])

		if tokens == nil then
			tokens = capacity
			last_ts = now
		end

		local delta = math.max(0, now - last_ts)
		tokens = math.min(capacity, tokens + delta * rate)

		if tokens < cost then
			return {0, tokens}
		end

		tokens = tokens - cost

		redis.call("HMSET", key,
			"tokens", tokens,
			"timestamp", now
		)

		redis.call("EXPIRE", key, math.ceil(capacity / rate * 2))

		return {1, tokens}
	`
)

// Init publishes a connected client. A failed attempt may be retried; an
// initialized client stays in use until Close is called.
func Init(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	snapshot := server.GetConfig()
	if snapshot == nil {
		return fmt.Errorf("redis configuration is required")
	}
	return InitWithConfig(ctx, snapshot.Redis())
}

// InitWithConfig owns a copy of the settings for this connection.
func InitWithConfig(ctx context.Context, config serverconfig.RedisConfig) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if strings.HasPrefix(config.Host, "[") && strings.HasSuffix(config.Host, "]") {
		address, err := netip.ParseAddr(config.Host[1 : len(config.Host)-1])
		if err != nil || !address.Is6() {
			return fmt.Errorf("redis bracketed host must be an IPv6 address")
		}
		config.Host = address.String()
	}
	if config.Host == "" || config.Host != strings.TrimSpace(config.Host) || strings.ContainsAny(config.Host, " \t\r\n/[]") {
		return fmt.Errorf("redis host must be a nonempty hostname or unbracketed IP address")
	}
	if strings.Contains(config.Host, ":") {
		if _, err := netip.ParseAddr(config.Host); err != nil {
			return fmt.Errorf("redis host is not a valid IP address")
		}
	}
	if config.Port < 1 || config.Port > 65535 || config.DB < 0 {
		return fmt.Errorf("redis port must be between 1 and 65535 and database must be nonnegative")
	}

	lifecycleMu.Lock()
	defer lifecycleMu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	if Get() != nil {
		return nil
	}
	client := redis.NewClient(&redis.Options{
		Addr:                  net.JoinHostPort(config.Host, strconv.Itoa(config.Port)),
		Password:              config.Password,
		DB:                    config.DB,
		ContextTimeoutEnabled: true,
	})
	ctx, cancel := context.WithTimeout(ctx, server.DefaultConnectTimeout)
	defer cancel()
	if err := client.Ping(ctx).Err(); err != nil {
		_ = client.Close()
		return fmt.Errorf("failed to connect to Redis: %w", err)
	}
	if err := ctx.Err(); err != nil {
		_ = client.Close()
		return err
	}
	connected := &Client{
		client:           client,
		config:           &config,
		luaDeleteIfEqual: redis.NewScript(luaDeleteIfEqualScript),
		luaTokenBucket:   redis.NewScript(luaTokenBucketScript),
	}
	clientMu.Lock()
	globalClient = connected
	clientMu.Unlock()
	if logger := common.Logger; logger != nil {
		logger.Info("Redis client initialized", zap.String("host", config.Host), zap.Int("port", config.Port), zap.Int("db", config.DB))
	}
	return nil
}

// Get gets global Redis client instance
func Get() *Client {
	clientMu.RLock()
	defer clientMu.RUnlock()
	return globalClient
}

// Close closes Redis client
func Close() error {
	lifecycleMu.Lock()
	defer lifecycleMu.Unlock()
	clientMu.Lock()
	previous := globalClient
	globalClient = nil
	clientMu.Unlock()
	if previous != nil && previous.client != nil {
		return previous.client.Close()
	}
	return nil
}

// IsEnabled checks if Redis is enabled (configured and initialized)
func IsEnabled() bool {
	client := Get()
	return client != nil && client.client != nil
}

// Health is a read-only check. It never leaves probe keys in the selected database.
func (r *Client) Health(ctx context.Context) bool {
	return r.PingContext(ctx) == nil
}

func (*Client) Type() string { return "redis" }

// Info returns Redis server information
func (r *Client) Info(ctx context.Context) map[string]interface{} {
	if r == nil || r.client == nil {
		return nil
	}
	infoStr, err := r.client.Info(ctx).Result()
	if err != nil {
		common.Warn("Failed to get Redis info", zap.Error(err))
		return nil
	}

	// Parse info string to map
	info := make(map[string]string)
	lines := splitLines(infoStr)
	for _, line := range lines {
		if line == "" || line[0] == '#' {
			continue
		}
		parts := splitN(line, ":", 2)
		if len(parts) == 2 {
			info[parts[0]] = parts[1]
		}
	}

	result := map[string]interface{}{
		"redis_version":             info["redis_version"],
		"server_mode":               getServerMode(info),
		"used_memory":               info["used_memory_human"],
		"total_system_memory":       info["total_system_memory_human"],
		"mem_fragmentation_ratio":   info["mem_fragmentation_ratio"],
		"connected_clients":         parseInt(info["connected_clients"]),
		"blocked_clients":           parseInt(info["blocked_clients"]),
		"instantaneous_ops_per_sec": parseInt(info["instantaneous_ops_per_sec"]),
		"total_commands_processed":  parseInt(info["total_commands_processed"]),
	}
	return result
}

func getServerMode(info map[string]string) string {
	if mode, ok := info["server_mode"]; ok {
		return mode
	}
	return info["redis_mode"]
}

func splitLines(s string) []string {
	var lines []string
	start := 0
	for i := 0; i < len(s); i++ {
		if s[i] == '\n' {
			lines = append(lines, s[start:i])
			start = i + 1
		}
	}
	if start < len(s) {
		lines = append(lines, s[start:])
	}
	return lines
}

func splitN(s, sep string, n int) []string {
	if n <= 0 {
		return []string{s}
	}
	idx := -1
	for i := 0; i < len(s)-len(sep)+1; i++ {
		if s[i:i+len(sep)] == sep {
			idx = i
			break
		}
	}
	if idx == -1 {
		return []string{s}
	}
	return []string{s[:idx], s[idx+len(sep):]}
}

func parseInt(s string) int {
	v, _ := strconv.Atoi(s)
	return v
}

// IsAlive checks if Redis client is alive
func (r *Client) IsAlive() bool {
	return r.client != nil
}

// Exist checks if key exists
func (r *Client) Exist(ctx context.Context, key string) (bool, error) {
	if r == nil || r.client == nil {
		return false, nil
	}
	exists, err := r.client.Exists(ctx, key).Result()
	if err != nil {
		common.Warn("Redis Exist error", zap.String("key", key), zap.Error(err))
		return false, err
	}
	return exists > 0, nil
}

// Get gets value by key
func (r *Client) Get(ctx context.Context, key string) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	if r == nil || r.client == nil {
		return "", fmt.Errorf("redis is not initialized")
	}
	val, err := r.client.Get(ctx, key).Result()
	if errors.Is(err, redis.Nil) {
		return "", nil
	}
	if err != nil {
		common.Warn("Redis Get error", zap.String("key", key), zap.Error(err))
		return "", err
	}
	return val, nil
}

// SetObj sets object with JSON serialization
func (r *Client) SetObj(ctx context.Context, key string, obj interface{}, exp time.Duration) bool {
	if r == nil || r.client == nil {
		return false
	}
	data, err := json.Marshal(obj)
	if err != nil {
		common.Warn("Redis SetObj marshal error", zap.String("key", key), zap.Error(err))
		return false
	}
	if err := r.client.Set(ctx, key, data, exp).Err(); err != nil {
		common.Warn("Redis SetObj error", zap.String("key", key), zap.Error(err))
		return false
	}
	return true
}

// GetObj gets and unmarshals object from Redis
func (r *Client) GetObj(ctx context.Context, key string, dest interface{}) bool {
	if r == nil || r.client == nil {
		return false
	}
	data, err := r.client.Get(ctx, key).Result()
	if errors.Is(err, redis.Nil) {
		return false
	}
	if err != nil {
		common.Warn("Redis GetObj error", zap.String("key", key), zap.Error(err))
		return false
	}
	if err := json.Unmarshal([]byte(data), dest); err != nil {
		common.Warn("Redis GetObj unmarshal error", zap.String("key", key), zap.Error(err))
		return false
	}
	return true
}

// Set sets value with expiration
func (r *Client) Set(ctx context.Context, key string, value string, exp time.Duration) bool {
	if r == nil || r.client == nil {
		return false
	}
	if err := r.client.Set(ctx, key, value, exp).Err(); err != nil {
		common.Warn("Redis Set error", zap.String("key", key), zap.Error(err))
		return false
	}
	return true
}

// SetNX distinguishes contention from a failed write.
func (r *Client) SetNX(ctx context.Context, key, value string, exp time.Duration) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if r == nil || r.client == nil {
		return false, fmt.Errorf("redis is not initialized")
	}
	return r.client.SetNX(ctx, key, value, exp).Result()
}

// SAdd adds member to set
func (r *Client) SAdd(ctx context.Context, key string, member string) bool {
	if r == nil || r.client == nil {
		return false
	}
	if err := r.client.SAdd(ctx, key, member).Err(); err != nil {
		common.Warn("Redis SAdd error", zap.String("key", key), zap.Error(err))
		return false
	}
	return true
}

// SRem removes member from set
func (r *Client) SRem(ctx context.Context, key string, member string) bool {
	if r == nil || r.client == nil {
		return false
	}
	if err := r.client.SRem(ctx, key, member).Err(); err != nil {
		common.Warn("Redis SRem error", zap.String("key", key), zap.Error(err))
		return false
	}
	return true
}

// SMembers returns all members of a set
func (r *Client) SMembers(ctx context.Context, key string) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if r == nil || r.client == nil {
		return nil, fmt.Errorf("redis is not initialized")
	}
	members, err := r.client.SMembers(ctx, key).Result()
	if err != nil {
		common.Warn("Redis SMembers error", zap.String("key", key), zap.Error(err))
		return nil, err
	}
	return members, nil
}

// SIsMember checks if member exists in set
func (r *Client) SIsMember(ctx context.Context, key string, member string) bool {
	if r == nil || r.client == nil {
		return false
	}
	ok, err := r.client.SIsMember(ctx, key, member).Result()
	if err != nil {
		common.Warn("Redis SIsMember error", zap.String("key", key), zap.Error(err))
		return false
	}
	return ok
}

// ZAdd adds member with score to sorted set
func (r *Client) ZAdd(ctx context.Context, key string, member string, score float64) bool {
	if r == nil || r.client == nil {
		return false
	}
	if err := r.client.ZAdd(ctx, key, redis.Z{Score: score, Member: member}).Err(); err != nil {
		common.Warn("Redis ZAdd error", zap.String("key", key), zap.Error(err))
		return false
	}
	return true
}

// ZCount returns count of members with score in range
func (r *Client) ZCount(ctx context.Context, key string, min, max float64) int64 {
	if r == nil || r.client == nil {
		return 0
	}
	count, err := r.client.ZCount(ctx, key, fmt.Sprintf("%f", min), fmt.Sprintf("%f", max)).Result()
	if err != nil {
		common.Warn("Redis ZCount error", zap.String("key", key), zap.Error(err))
		return 0
	}
	return count
}

// ZPopMin pops minimum score members from sorted set
func (r *Client) ZPopMin(ctx context.Context, key string, count int) ([]redis.Z, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if r == nil || r.client == nil {
		return nil, fmt.Errorf("redis is not initialized")
	}
	members, err := r.client.ZPopMin(ctx, key, int64(count)).Result()
	if err != nil {
		common.Warn("Redis ZPopMin error", zap.String("key", key), zap.Error(err))
		return nil, err
	}
	return members, nil
}

// ZRangeByScore returns members with score in range
func (r *Client) ZRangeByScore(ctx context.Context, key string, min, max float64) ([]string, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if r == nil || r.client == nil {
		return nil, fmt.Errorf("redis is not initialized")
	}
	members, err := r.client.ZRangeByScore(ctx, key, &redis.ZRangeBy{
		Min: fmt.Sprintf("%f", min),
		Max: fmt.Sprintf("%f", max),
	}).Result()
	if err != nil {
		common.Warn("Redis ZRangeByScore error", zap.String("key", key), zap.Error(err))
		return nil, err
	}
	return members, nil
}

// ZRemRangeByScore removes members with score in range
func (r *Client) ZRemRangeByScore(ctx context.Context, key string, min, max float64) int64 {
	if r == nil || r.client == nil {
		return 0
	}
	count, err := r.client.ZRemRangeByScore(ctx, key, fmt.Sprintf("%f", min), fmt.Sprintf("%f", max)).Result()
	if err != nil {
		common.Warn("Redis ZRemRangeByScore error", zap.String("key", key), zap.Error(err))
		return 0
	}
	return count
}

// IncrBy increments key by increment
func (r *Client) IncrBy(ctx context.Context, key string, increment int64) (int64, error) {
	if r == nil || r.client == nil {
		return 0, nil
	}
	val, err := r.client.IncrBy(ctx, key, increment).Result()
	if err != nil {
		common.Warn("Redis IncrBy error", zap.String("key", key), zap.Error(err))
		return 0, err
	}
	return val, nil
}

// DecrBy decrements key by decrement
func (r *Client) DecrBy(ctx context.Context, key string, decrement int64) (int64, error) {
	if r == nil || r.client == nil {
		return 0, nil
	}
	val, err := r.client.DecrBy(ctx, key, decrement).Result()
	if err != nil {
		common.Warn("Redis DecrBy error", zap.String("key", key), zap.Error(err))
		return 0, err
	}
	return val, nil
}

// GenerateAutoIncrementID generates auto-increment ID
func (r *Client) GenerateAutoIncrementID(ctx context.Context, keyPrefix string, namespace string, increment int64, ensureMinimum *int64) int64 {
	if r == nil || r.client == nil {
		return -1
	}
	if keyPrefix == "" {
		keyPrefix = "id_generator"
	}
	if namespace == "" {
		namespace = "default"
	}
	if increment == 0 {
		increment = 1
	}

	redisKey := fmt.Sprintf("%s:%s", keyPrefix, namespace)

	if err := ctx.Err(); err != nil {
		return -1
	}
	if ensureMinimum != nil {
		// WATCH preserves int64 precision when two callers race to raise the floor.
		for {
			var id int64
			err := r.client.Watch(ctx, func(tx *redis.Tx) error {
				current, err := tx.Get(ctx, redisKey).Int64()
				missing := errors.Is(err, redis.Nil)
				if err != nil && !missing {
					return err
				}
				if missing || current < *ensureMinimum {
					id = *ensureMinimum
					if missing {
						id = max(1, id)
					}
					_, err = tx.TxPipelined(ctx, func(pipe redis.Pipeliner) error {
						pipe.Set(ctx, redisKey, id, 0)
						return nil
					})
					return err
				}
				// No other writer in this generator can decrease the floor.
				id, err = tx.IncrBy(ctx, redisKey, increment).Result()
				return err
			}, redisKey)
			if errors.Is(err, redis.TxFailedErr) && ctx.Err() == nil {
				continue
			}
			if err != nil {
				return -1
			}
			return id
		}
	}
	nextID, err := r.client.IncrBy(ctx, redisKey, increment).Result()
	if err != nil {
		return -1
	}
	return nextID
}

// Transaction reports whether this caller actually inserted the key.
func (r *Client) Transaction(ctx context.Context, key string, value string, exp time.Duration) bool {
	ok, err := r.SetNX(ctx, key, value, exp)
	return err == nil && ok
}

// QueueDatasetTasks appends a complete SQL submission to its streams. Redis can
// retry EVAL after a lost reply, so the first task ID also identifies the batch.
func (r *Client) QueueDatasetTasks(ctx context.Context, streams []string, messages []map[string]any) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if r == nil || r.client == nil || len(messages) == 0 || len(streams) != len(messages) {
		return fmt.Errorf("invalid dataset task batch")
	}
	id, ok := messages[0]["id"].(string)
	if !ok || id == "" {
		return fmt.Errorf("dataset task ID required")
	}
	keys := make([]string, 1, len(streams)+1)
	keys[0] = "dataset-published:" + id
	args := make([]any, len(messages))
	for i, msg := range messages {
		data, err := json.Marshal(msg)
		if err != nil {
			return err
		}
		keys = append(keys, streams[i])
		args[i] = string(data)
	}
	return r.client.Eval(ctx, `if redis.call("EXISTS",KEYS[1]) == 1 then return 1 end
 for i=2,#KEYS do
   local kind=redis.call("TYPE",KEYS[i]).ok
   if kind~="none" and kind~="stream" then return redis.error_reply("dataset queue is not a stream") end
 end
 for i=2,#KEYS do redis.call("XADD",KEYS[i],"*","message",ARGV[i-1]) end
 redis.call("SET",KEYS[1],"1","EX",86400)
 return 1`, keys, args...).Err()
}

func waitForRedis(ctx context.Context, interval time.Duration) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(interval):
		return ctx.Err()
	}
}

// QueueConsumer consumes a message from Redis Stream
func (r *Client) QueueConsumer(ctx context.Context, queueName, groupName, consumerName string, msgID string) (*Message, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if r == nil || r.client == nil {
		return nil, fmt.Errorf("redis is not initialized")
	}

	if msgID == "" {
		msgID = ">"
	}
	err := r.client.XGroupCreateMkStream(ctx, queueName, groupName, "0").Err()
	if err != nil && !redis.HasErrorPrefix(err, "BUSYGROUP") {
		return nil, err
	}
	// A Redis BLOCK command cannot be interrupted by cancel alone on a warm
	// connection. Bound each read while retaining the five-second idle window.
	until := time.Now().Add(5 * time.Second)
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		wait := min(200*time.Millisecond, time.Until(until))
		if wait < time.Millisecond {
			return nil, nil
		}
		messages, err := r.client.XReadGroup(ctx, &redis.XReadGroupArgs{
			Group: groupName, Consumer: consumerName, Streams: []string{queueName, msgID}, Count: 1, Block: wait,
		}).Result()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if errors.Is(err, redis.Nil) {
			continue
		}
		if err != nil {
			return nil, err
		}
		if len(messages) == 0 || len(messages[0].Messages) == 0 {
			return nil, nil
		}
		msg := messages[0].Messages[0]
		var data map[string]any
		body, ok := msg.Values["message"].(string)
		if !ok || json.Unmarshal([]byte(body), &data) != nil || data == nil {
			return nil, fmt.Errorf("invalid stream message %s", msg.ID)
		}
		return &Message{consumer: r.client, queueName: queueName, groupName: groupName, msgID: msg.ID, message: data}, nil
	}
}

// Ack acknowledges the message
func (m *Message) Ack(ctx context.Context) bool {
	if m.consumer == nil || ctx.Err() != nil {
		return false
	}
	count, err := m.consumer.XAck(ctx, m.queueName, m.groupName, m.msgID).Result()
	return err == nil && count == 1
}

// GetMessage returns the message data
func (m *Message) GetMessage() map[string]interface{} {
	return m.message
}

// GetMsgID returns the message ID
func (m *Message) GetMsgID() string {
	return m.msgID
}

// GetPendingMsg gets pending messages
func (r *Client) GetPendingMsg(ctx context.Context, queue, groupName string) ([]redis.XPendingExt, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if r == nil || r.client == nil {
		return nil, fmt.Errorf("redis is not initialized")
	}
	msgs, err := r.client.XPendingExt(ctx, &redis.XPendingExtArgs{
		Stream: queue,
		Group:  groupName,
		Start:  "-",
		End:    "+",
		Count:  10,
	}).Result()
	if err != nil {
		if err.Error() != "No such key" {
			common.Warn("Redis GetPendingMsg error", zap.Error(err))
		}
		return nil, err
	}
	return msgs, nil
}

// RequeueMsg acknowledges the original only after the replacement has been written.
func (r *Client) RequeueMsg(ctx context.Context, queue, groupName, msgID string) error {
	if r == nil || r.client == nil {
		return fmt.Errorf("redis is not initialized")
	}
	msgs, err := r.client.XRange(ctx, queue, msgID, msgID).Result()
	if err != nil {
		return err
	}
	if len(msgs) == 0 {
		return fmt.Errorf("queued message missing")
	}
	if err := r.client.XAdd(ctx, &redis.XAddArgs{Stream: queue, Values: msgs[0].Values}).Err(); err != nil {
		return err
	}
	return r.client.XAck(ctx, queue, groupName, msgID).Err()
}

// QueueInfo returns queue group info
func (r *Client) QueueInfo(ctx context.Context, queue, groupName string) (map[string]interface{}, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if r == nil || r.client == nil {
		return nil, fmt.Errorf("redis is not initialized")
	}

	for i := 0; i < 3; i++ {
		groups, err := r.client.XInfoGroups(ctx, queue).Result()
		if err != nil {
			if i == 2 {
				return nil, err
			}
			if err := waitForRedis(ctx, 100*time.Millisecond); err != nil {
				return nil, err
			}
			continue
		}

		for _, g := range groups {
			if g.Name == groupName {
				return map[string]interface{}{
					"name":           g.Name,
					"consumers":      g.Consumers,
					"pending":        g.Pending,
					"last_delivered": g.LastDeliveredID,
				}, nil
			}
		}
		return nil, nil
	}
	return nil, nil
}

// DeleteIfEqual only removes the value held by this owner.
func (r *Client) DeleteIfEqual(ctx context.Context, key, expectedValue string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if r == nil || r.client == nil || r.luaDeleteIfEqual == nil {
		return false, fmt.Errorf("redis is not initialized")
	}
	n, err := r.luaDeleteIfEqual.Run(ctx, r.client, []string{key}, expectedValue).Int64()
	return n == 1, err
}

// Delete deletes a key
func (r *Client) Delete(ctx context.Context, key string) bool {
	if r == nil || r.client == nil {
		return false
	}
	if err := r.client.Del(ctx, key).Err(); err != nil {
		common.Warn("Redis Delete error", zap.String("key", key), zap.Error(err))
		return false
	}
	return true
}

// Expire sets expiration on a key
func (r *Client) Expire(ctx context.Context, key string, exp time.Duration) bool {
	if r == nil || r.client == nil {
		return false
	}
	if err := r.client.Expire(ctx, key, exp).Err(); err != nil {
		common.Warn("Redis Expire error", zap.String("key", key), zap.Error(err))
		return false
	}
	return true
}

// TTL gets remaining time to live of a key
func (r *Client) TTL(ctx context.Context, key string) time.Duration {
	if r == nil || r.client == nil {
		return -2
	}
	ttl, err := r.client.TTL(ctx, key).Result()
	if err != nil {
		common.Warn("Redis TTL error", zap.String("key", key), zap.Error(err))
		return -2
	}
	return ttl
}

// DistributedLock distributed lock implementation
type DistributedLock struct {
	client          *Client
	lockKey         string
	lockValue       string
	timeout         time.Duration
	blockingTimeout time.Duration
}

// NewDistributedLock creates a new distributed lock
func NewDistributedLock(lockKey string, lockValue string, timeout time.Duration, blockingTimeout time.Duration) *DistributedLock {
	client := Get()
	if client == nil {
		return nil
	}
	if lockValue == "" {
		lockValue = uuid.New().String()
	}
	return &DistributedLock{
		client:          client,
		lockKey:         lockKey,
		lockValue:       lockValue,
		timeout:         timeout,
		blockingTimeout: blockingTimeout,
	}
}

// Acquire retries an abandoned claim by the same owner.
func (l *DistributedLock) Acquire(ctx context.Context) (bool, error) {
	if l == nil || l.client == nil {
		return false, fmt.Errorf("redis lock is not initialized")
	}
	if _, err := l.client.DeleteIfEqual(ctx, l.lockKey, l.lockValue); err != nil {
		return false, err
	}
	return l.client.SetNX(ctx, l.lockKey, l.lockValue, l.timeout)
}

// SpinAcquire waits for contention only. Transport errors return immediately.
func (l *DistributedLock) SpinAcquire(ctx context.Context) error {
	if l != nil && l.blockingTimeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, l.blockingTimeout)
		defer cancel()
	}
	for {
		ok, err := l.Acquire(ctx)
		if err != nil || ok {
			return err
		}
		if err := waitForRedis(ctx, 100*time.Millisecond); err != nil {
			return err
		}
	}
}

func (l *DistributedLock) Release(ctx context.Context) bool {
	if l == nil || l.client == nil {
		return false
	}
	ok, err := l.client.DeleteIfEqual(ctx, l.lockKey, l.lockValue)
	return err == nil && ok
}

// TokenBucket token bucket rate limiter
type TokenBucket struct {
	client   *Client
	key      string
	capacity float64
	rate     float64
}

// NewTokenBucket creates a new token bucket
func NewTokenBucket(key string, capacity, rate float64) *TokenBucket {
	client := Get()
	if client == nil {
		return nil
	}
	return &TokenBucket{
		client:   client,
		key:      key,
		capacity: capacity,
		rate:     rate,
	}
}

// Allow checks if request is allowed
func (tb *TokenBucket) Allow(ctx context.Context, cost float64) (bool, float64) {
	if ctx.Err() != nil {
		return false, 0
	}
	if tb.client == nil || tb.client.client == nil {
		return true, 0
	}
	now := float64(time.Now().Unix())

	result, err := tb.client.luaTokenBucket.Run(ctx, tb.client.client, []string{tb.key},
		tb.capacity, tb.rate, now, cost).Result()
	if err != nil {
		if ctx.Err() != nil {
			return false, 0
		}
		common.Warn("TokenBucket Allow error", zap.Error(err))
		return true, 0
	}

	values := result.([]interface{})
	allowed := values[0].(int64) == 1
	tokens := values[1].(int64)
	return allowed, float64(tokens)
}

// GetClient returns the underlying go-redis client for advanced usage
func (r *Client) GetClient() *redis.Client {
	if r == nil {
		return nil
	}
	return r.client
}

// EvalTokenBucketStrict is the fail-closed counterpart to TokenBucket.Allow.
// It surfaces Lua errors and the uninitialised-Redis case to the caller so
// security gates (e.g. webhook rate limiter) can deny on transport failure
// rather than silently passing traffic. The existing TokenBucket.Allow
// silently fails-open and is reserved for the chat driver path where
// transient Redis outages should not block traffic.
//
// Cost is fixed at 1.0; callers wanting variable cost should compose their
// own Lua. ctx is used for both the EVALSHA round-trip and the deadline.
func (r *Client) EvalTokenBucketStrict(
	ctx context.Context, key string, capacity, rate float64,
) (allowed bool, err error) {
	if r == nil || r.client == nil {
		return false, fmt.Errorf("redis: not initialised")
	}
	now := float64(time.Now().Unix())
	res, err := r.luaTokenBucket.Run(ctx, r.client, []string{key},
		capacity, rate, now, 1.0).Result()
	if err != nil {
		return false, fmt.Errorf("token bucket: %w", err)
	}
	values, ok := res.([]interface{})
	if !ok || len(values) < 1 {
		return false, fmt.Errorf("token bucket: malformed reply")
	}
	allowedI, ok := values[0].(int64)
	if !ok {
		return false, fmt.Errorf("token bucket: malformed reply")
	}
	return allowedI == 1, nil
}

// RandomSleep sleeps for random duration between min and max milliseconds
func RandomSleep(minMs, maxMs int) {
	duration := time.Duration(rand.Intn(maxMs-minMs)+minMs) * time.Millisecond
	time.Sleep(duration)
}

// PingContext checks connectivity without allocating health keys.
func (r *Client) PingContext(ctx context.Context) error {
	if r == nil || r.client == nil {
		return fmt.Errorf("redis is not initialized")
	}
	return r.client.Ping(ctx).Err()
}
