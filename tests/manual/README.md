# tests/manual —— 手动性能/压测脚本

本目录**不被 pytest 收集**（见 pyproject `addopts --ignore=tests/manual`）。

这些脚本依赖运行中的服务器/真实 LLM/数据库，用于手动性能验证与压测：

```bash
uv run python -m pytest tests/manual/test_db_resilience.py -q          # 需要真实 DB
uv run python -m pytest tests/manual/test_llm_async_performance.py -q  # 需要 LLM 配置
uv run python -m pytest tests/manual/test_upload_concurrent_performance.py -q  # 需要运行中的服务器
```

模型网关的真实上游验证是一个脚本，不经过 pytest（输入见脚本开头的说明）：

```bash
uv run python tests/manual/model_gateway_live.py   # 需要真实模型服务的地址与凭据
```

模型网关对真实编程客户端的验收也是一个脚本：它在本进程起网关和一个按脚本应答的假上游，再启动本机安装的
Claude Code 和 Codex（各用独立的空配置目录），不出网、不计费。`--corpus` 把客户端请求的形状（不含提示词、
路径和凭据）写进 `tests/fixtures/model_gateway/clients`，供 `tests/unit/test_model_gateway_client_corpus.py` 回放；
客户端升级后重跑一次即可更新语料：

```bash
PYTHONPATH=. uv run --no-sync python tests/manual/model_gateway_clients.py --out <目录> --corpus
```

- 常规单元测试请写到 `tests/unit/`（纯净、无网络、外部依赖全部 monkeypatch）
- 需要真实服务的自动化测试写到 `tests/integration/` 并打 `@pytest.mark.integration`
