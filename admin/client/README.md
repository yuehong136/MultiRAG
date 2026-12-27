# MultiRAG Admin Service & CLI

### Introduction

Admin Service is a dedicated management component designed to monitor, maintain, and administrate the MultiRAG system. It provides comprehensive tools for ensuring system stability, performing operational tasks, and managing users and permissions efficiently.

The service reports health information for configured components, including the MultiRAG server, Task Executor processes, databases, retrieval engines, Redis, and object storage. `LIST SERVICES;` and `SHOW SERVICE <id>;` run checks on demand through the [service manager](../server/services.py) and [component health probes](../../api/utils/health_utils.py); the returned details depend on the component. The Python service manager currently leaves restart and shutdown operations unimplemented.

For user and system management, it supports listing, creating, modifying, and deleting users and their associated resources like knowledge bases and Agents.

Built with scalability and reliability in mind, the Admin Service ensures smooth system operation and simplifies maintenance workflows.

It consists of a server-side Service and a command-line client (CLI), both implemented in Python. User commands are parsed using the Lark parsing toolkit.

- **Admin Service**: A backend service that interfaces with the MultiRAG system to execute administrative operations and monitor its status.
- **MultiRAG CLI**: A command-line interface that allows users to connect to the Admin Service and issue commands for system management.



### Starting the Admin Service

#### Launching from source code

1. Before start Admin Service, please make sure MultiRAG system is already started.

2. Launch from source code:

   ```bash
   python admin/server/admin_server.py
   ```
   The service will start and listen for incoming connections from the CLI on the configured port. 

#### Using docker image

1. Before startup, please configure the `docker_compose.yml`  file to enable admin server:

   ```bash
   command:
     - --enable-adminserver
   ```

2. Start the containers, the service will start and listen for incoming connections from the CLI on the configured port.



### Using the MultiRAG CLI

1.  Ensure the Admin Service is running.
2.  From the repository root, install the Python admin client in an isolated tool environment.

    ```bash
    uv tool install ./admin/client
    ```

    You can also use `pipx install ./admin/client`. The [Go client](../../internal/cli/README.md)
    has the same executable name. Use `./bin/multirag-cli` to select the Go build.
3.  Launch the CLI client:
    ```bash
    multirag-cli -h 127.0.0.1 -p 8130
    ```
    You will be prompted to enter the superuser's password to log in.
    The default password is admin.

    **Parameters:**
    
    - -h: MultiRAG admin server host address
    
    - -p: MultiRAG admin server port



常规 JSON 命令先检查 HTTP 状态，再检查响应中的业务码。错误页、空响应、缺失或冲突的业务码都视为失败，命令不会把错误页打印到终端。创建模型供应商时，只有明确的重复注册提示才允许继续添加实例。设置文档元数据时优先使用文档返回的 `dataset_id`，旧记录可使用 `kb_id`。

## Supported Commands

Commands are case-insensitive and must be terminated with a semicolon (`;`).

### Service Management Commands

-   `LIST SERVICES;`
    -   Lists all available services within the MultiRAG system.
-   `SHOW SERVICE <id>;`
    -   Shows detailed status information for the service identified by `<id>`.


### Operation logs

`LIST USER 'member@example.invalid' LOGS 30;` requires an admin session.
See [Admin operation logs](COMMAND.md#admin-operation-logs) for the default
window and the community server response.

### Token Statistics

Use `STATS USER 'member@example.invalid' DAY;`, `STATS USERS TOP 5;`, or
`STATS SUMMARY;` after an admin login. The community server reports HTTP 501.
See [Admin token statistics](COMMAND.md#admin-token-statistics) for time ranges and defaults.

### User Management Commands

-   `LIST USERS;`
    -   Lists all users known to the system.
-   `SHOW USER '<username>';`
    -   Shows details and permissions for the specified user. The username must be enclosed in single or double quotes.

- `CREATE USER <username> <password>;`
  - Create user by username and password. The username and password must be enclosed in single or double quotes.

-   `DROP USER '<username>';`
    -   Removes the specified user from the system. Use with caution.
-   `ALTER USER PASSWORD '<username>' '<new_password>';`
    -   Changes the password for the specified user.
-   `ALTER USER ACTIVE <username> <on/off>;`
    -   Changes the user to active or inactive.


### Data and Agent Commands

-   `LIST DATASETS OF '<username>';`
    -   Lists the datasets associated with the specified user.
-   `LIST AGENTS OF '<username>';`
    -   Lists the agents associated with the specified user.

### Meta-Commands

Meta-commands are prefixed with a backslash (`\`).

-   `\?` or `\help`
    -   Shows help information for the available commands.
-   `\q` or `\quit`
    -   Exits the CLI application.

## Examples

```commandline
multirag> list users;
+-------------------------------+------------------------+-----------+-------------+
| create_date                   | email                  | is_active | nickname    |
+-------------------------------+------------------------+-----------+-------------+
| Fri, 22 Nov 2024 16:03:41 GMT | admin@datav.com   | 1         | admin     |
| Fri, 22 Nov 2024 16:10:55 GMT | dxl@datav.com     | 1         | dxl       |
+-------------------------------+------------------------+-----------+-------------+

multirag> list services;
+----+---------------+-----------------+-------+-----------------+---------+--------------------------------------------------------------------------------------------------------------------------------------------+
| id | name          | host            | port  | service_type    | status  | extra                                                                                                                                      |
+----+---------------+-----------------+-------+-----------------+---------+--------------------------------------------------------------------------------------------------------------------------------------------+
| 0  | multirag_0    | 127.0.0.1       | 8123  | multirag_server | Alive   | {'secret_key': 'multirag', 'admin_require_superuser': False}                                                                               |
| 1  | postgresql    | 127.0.0.1       | 5432  | metadata        | Alive   | {'meta_type': 'postgresql', 'username': 'usr_ai', 'password': '123456', 'dbname': 'postgres', 'max_connections': 100, 'stale_timeout': 30} |
| 2  | minio         | 127.0.0.1       | 9000  | file_store      | Alive   | {'store_type': 'minio', 'user': 'minioadmin', 'password': '12345678', 'workflow_bucket': 'multirag-workflow'}                              |
| 3  | milvus        | 127.0.0.1       | 19530 | retrieval       | Alive   | {'retrieval_type': 'milvus', 'username': 'root', 'password': 'Milvus'}                                                                     |
| 4  | elasticsearch | localhost       | 1200  | retrieval       | Timeout | {'retrieval_type': 'elasticsearch', 'username': 'elastic', 'password': 'infini_rag_flow'}                                                  |
| 5  | infinity      | infinity        | 23817 | retrieval       | Timeout | {'retrieval_type': 'infinity', 'db_name': 'default_db'}                                                                                    |
| 6  | vastbase      | 192.168.188.210 | 5434  | retrieval       | Timeout | {'retrieval_type': 'vastbase', 'database': 'datav', 'user': 'datav', 'schema': 'public'}                                                   |
| 7  | redis         | 127.0.0.1       | 6379  | cache           | Alive   | {'database': 1}                                                                                                                            |
| 8  | task_executor | -               | -     | task_executor   | Alive   | {'message_queue_type': 'redis'}                                                                                                            |
+----+---------------+-----------------+-------+-----------------+---------+--------------------------------------------------------------------------------------------------------------------------------------------+
```


## 系统变量（Admin）

`LIST VARS;` 按名称排序，返回 `data_type`、`name`、`setting_type=config`、`value`。
`SHOW VAR mail.server;` 优先精确查询；无同名变量时，`SHOW VAR mail.;` 返回名称前缀匹配项。
前缀中的 `%`、`_` 按字面匹配。

```sql
SET VAR mail.port 0;
SET VAR mail.use_tls false;
SET VAR mail.server 'local host';
SET VAR mail.password '';
SET VAR sandbox.local '{"timeout":30}';
```

变量写入使用其声明的 `string`、`integer`/`int`、`bool`/`boolean` 或 `json` 类型校验。
布尔值仅接受 `true`、`false`，无效值在写库前拒绝。新键以 `sandbox.` 开头时声明为 JSON，
以 `.enabled` 结尾时声明为 bool，其余声明为 string。`SHOW VAR` 将名称用 UTF-8 编码、标准 Base64 转换并转义为 GET 路径段。
单命令执行遇到解析、鉴权或变量请求失败时返回非零退出码；交互模式显示错误后继续等待输入。
