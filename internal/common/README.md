# Go 公共日志

Go 并行实现通过 `multirag/internal/common` 使用 Zap 日志；不依赖 server、service
或 handler，因此配置加载也能直接记录日志。Python 生产后端沿用自己的日志设施。

包初始化即创建 stdout console logger，默认 info；调用 `Init` 前的 info/warn/error
不会静默丢失。`Init` 与 `SetLogLevel` 仅更新同一个 `zap.AtomicLevel`，保留 `Logger`、
`Sugar` 及已被 heartbeat、配置模块等捕获的对象。两者接受 debug、info、warn /
warning、error、panic、fatal；非法值报错且保持当前级别。并发读取、调级和记录安全。
导出的 `Logger` / `Sugar` 应视为只读引用，不要自行重新赋值。

```go
import (
    "multirag/internal/common"
    "go.uber.org/zap"
)

common.Info("Started", zap.String("component", "worker"))
common.Error("Request failed", err)
common.Debug("Request details", zap.String("request_id", requestID))
common.Warn("Slow request", zap.Duration("duration", duration))
// Fatal 增加调用方文件/行号，Zap flush 后以状态 1 退出。
common.Fatal("Startup failed", zap.Error(err))
```

`cmd/multirag_server.go` 在配置加载前绑定控制台输出，加载后先调用 `SyncLog`，
再应用级别和文件轮转设置。配置失败时，`run` 返回错误，刷新日志后由主函数非零退出。
帮助和版本查询正常返回。`cmd/multirag-cli.go` 默认 warn，退出前也会刷新日志。

日志将文件名和行号放在消息前，使用短路径。错误字段在 debug 级别使用详细格式，
其余级别使用普通错误文本。HTTP 访问日志只记录路由模板和处理错误类型。
`GetLogLevel` 返回当前生效级别。终端或管道不支持 fsync 时，`SyncLog` 不改变退出状态。

API/admin 的 log_level 端点使用同一动态级别。验证入口：

```sh
go test -race ./internal/common ./internal/server ./internal/handler ./internal/admin \
  -run 'TestLog|TestConfigLogsBeforeLoggerInit|TestSystemLogLevelHTTP|TestAdminLogLevelHTTP'
go build ./internal/...
go vet ./internal/...
go build -o /tmp/multirag-server cmd/multirag_server.go
go build -o /tmp/multirag-cli cmd/multirag-cli.go
```
