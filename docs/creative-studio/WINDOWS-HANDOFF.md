# Windows 上用 Claude Code 接手 Cairvo Studio

**交接基线为 2026-12-23 UTC 的 P10A。** 第一件事是确认两个仓库的实际合并结果。第一条功能建议是 P10B 的「同镜两版表演，选一版保留」。Windows 和 WSL 2 尚未执行完整验收，不能套用 Mac 的通过记录。

[进度和后续任务](ROADMAP.md) · [合并前检查](INTEGRATION-20261223.md) · [三维引擎安装](P9.md) · [步态模型](P10A.md) · [本机实测](P10A-EVIDENCE.md)

## 直接交给 Claude Code 的第一条消息

```text
接手 Cairvo Studio。先读 MultiRAG 和 Web 各自的 AGENTS.md，再读后端
docs/creative-studio/WINDOWS-HANDOFF.md、ROADMAP.md、INTEGRATION-20261223.md
和 Web 的 src/pages/creative/CONTINUE.md。按两仓实际 HEAD、锁文件和实现复核，
保留当地未提交改动。先报告所在系统、两仓 SHA、Alembic 所有 head、P10A 能力和阻塞。
在新的隔离环境跑无付费复验。先确认《岚》样本、动作库、重定向和局部改稿，
再分别验证 Blender Lab、USD/OTIO 和 Kimodo，不跳过权限或隔离检查。
若目标环境尚不支持某个执行器，保留禁用状态，明确列出缺口，继续其他可验证工作。
后续开发优先做 P10B 的同镜 A/B 表演，锁定机位和脚步，只有用户选择的版本能被采纳。
沿用 P8 统一 Skill、MCP 和现有回执，前后端共同设计和验收。每阶段复核最新稳定版、
上游实际调用方和中外创作产品。及时按功能小批提交，记录已验证和未验证项。
不要自动合分支、推送、发布、更改共享数据库、沿用旧机器凭据或擅自外发素材。
```

## 1. 找到正确的两个仓库

建议目录为 `~/src/multirag` 和 `~/src/web`，名称可改。两个目录分别是完整的 Git 仓库。合并前 MultiRAG 的工作分支为 `main`，Web 为 `master`。以用户实际推送到 GitHub 的目标分支和**各自完整提交号**为准。

| 核对点 | MultiRAG | Web |
| --- | --- | --- |
| 最后 P10A 源码 | `1fa29d695397401ccb6fda5b0d429e481f121566` | `b1a6751b625cffcebfe70daca83a12bfe2172afa` |
| P10A 合同和指南 | `37852eabf` | `79fda740` |
| 后续交接入口 | 本文件与 [ROADMAP.md](ROADMAP.md) | `src/pages/creative/CONTINUE.md`，交接提交 `8654aabd` |
| 角色 | [api/media/lan/lan-1.glb](../../api/media/lan/lan-1.glb) | `src/assets/creative/lan-1.glb` |

下列示例从 MultiRAG 根目录运行。已克隆的目录如果有改动，先核对分支和工作树，避免覆盖。没有目标提交时核对实际远端、推送是否完成和浅克隆状态。压缩合并需要核对文件和行为。

```sh
git status --short --branch
git log -1 --format="%H %s"
git rev-parse --is-shallow-repository
git -C ../web status --short --branch
git -C ../web log -1 --format="%H %s"
git -C ../web rev-parse --is-shallow-repository
git ls-files --eol agent/sandbox/production/locomotion/requirements.lock examples/studio/grounded-acting/SKILL.md
```

**合并后先检查脚本头。** 旧组合的两支都从 P6 的 `b327cd6f8ea4` 出发，一起采用会产生 `4c97fdb1135b`、`1adf052be406` 双头。按[检查记录](INTEGRATION-20261223.md)判断最终组合是否仍有此问题。P7 到 P10A 复用原 Studio 表。其他业务线的迁移需要单独核实。

## 2. 选择运行方式

| 目标 | 建议 | 验证范围 |
| --- | --- | --- |
| 只做 Web、文档或协议 | Windows 原生 PowerShell 或 WSL 2。 | 前端与夹具能独立做。真实项目需连接授权的匹配后端。 |
| 复现完整制作 | 首选在 WSL 2 的 Linux 文件系统检出两仓，Claude Code、Git、Node、uv、API、测试与私有运行目录都使用该环境。Windows 浏览器打开本机页面。 | 这是待验证路线。需先过用户命名空间、文件权限、二进制依赖、离线执行与产物读回。 |
| 只看原有作品 | 用私有转移的审片页、MP4 或 Blender 工程。 | 无需模型、数据库和登录。离线包不恢复服务器项目身份、权限、任务或采用记录。 |

[Claude Code 安装说明](https://code.claude.com/docs/en/setup)覆盖 Windows 原生和 WSL。可在 PowerShell 用 `wsl.exe --list --verbose` 检查已安装的发行版及版本。使用 Linux 工具链时按 [Microsoft 文件系统建议](https://learn.microsoft.com/zh-cn/windows/wsl/filesystems)在 Linux 主目录工作。用原生工具时另用 Windows 路径。避免在同一检出交叉运行两套安装工具。项目代码、锁文件与 Skill 摘要按实际字节计算，出现换行漂移时先核对检出策略，不全仓转码。

在选定环境安装并登录 Claude Code 后，从后端仓启动。在 WSL Bash 中可以用下列命令。

```sh
claude --version
CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD=1 claude --add-dir ../web
```

若两个仓库都在 Windows 本地文件系统，在 MultiRAG 的 PowerShell 中可用下列写法。

```powershell
claude --version
$env:CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD = "1"
claude --add-dir ..\web
```

[额外目录](https://code.claude.com/docs/en/cli-reference)授予目录访问，不会自然加载该目录的所有配置。[Claude Code 记忆加载](https://code.claude.com/docs/en/memory)说明如何启用外加目录的 `CLAUDE.md`。两仓各有一个导入 `AGENTS.md` 的入口。请让 Claude 显式核对两份规则和本次任务相关的专题。无需授予整个主目录访问权，也不用把 Studio 的私有渲染工具注册到 Claude 全局设置。

## 3. 先做不发模型请求的检查

以下命令使用 WSL Bash。独立检出并读过本地安装脚本后执行，已有环境可以先查版本和依赖。`npm ci` 会重建当前检出的依赖目录。Web 以 `.nvmrc`、`package.json` 和锁文件为准。上次实测 Node 24.22.3、npm 11.9.0。后端按 [pyproject.toml](../../pyproject.toml) 使用 uv 0.13.x，当前最低 0.13.10。API 支持 Python 3.12 和 3.13。三维运行环境单独使用 CPython 3.13。

```sh
# MultiRAG 根目录
sha256sum api/media/lan/lan-1.glb ../web/src/assets/creative/lan-1.glb
uv --version
uv lock --check
uv sync --group dev --frozen
uv run --no-sync alembic heads
```

两份 GLB 的 SHA-256 均应为 `85d32a80cdf3f35c09e657d19e76a9ea401c34b8bf18ff30e8775915b2dbfeef`。若已升级角色，改查该版授权和文件摘要。`alembic heads` 读取脚本，不能证明数据库已经升级。若为多头，先处理集成，暂停数据库迁移及依赖数据库的服务启动。独立的 Web 和纯计算检查仍可继续。

```sh
uv run --no-sync python -m pytest -q -rs \
  tests/unit/test_studio_movement.py tests/unit/test_studio_locomotion.py \
  tests/unit/test_studio_blocking.py tests/unit/test_studio_mcp_stage.py \
  tests/unit/test_studio_direction.py tests/unit/test_studio_director.py
```

```sh
# Web 根目录
node --version
npm --version
npm ci
npx --no-install vitest run src/pages/creative
npx --no-install vitest run src/locales/__tests__/korean.test.ts
npm run test:api
npm run test:product-ui
npm run build
```

首次未装引擎时记录跳过的可选测试。P10A 在 Mac 上有 294 项 Studio 回归、后端 158 项定向测试、44 项 SDK 和 11 项隔离 HTTP 用例通过。早期干净 Web 提交复现过韩语统计问题。当时 API 环境的 `uv pip check` 有 8 条已存在的依赖冲突。记录新机的实际结果，不预设相同数量，也不调整断言来换通过。

## 4. 分三步验证运行条件

### A. 先过平台隔离

[能力判定](../../agent/sandbox/production/policy.py)当前只接受 Darwin 的 `sandbox-exec` 或 Linux 的 `bwrap`。[执行器](../../agent/sandbox/production/runner.py)使用 `fcntl.flock`，[Lab 桥](../../agent/sandbox/production/engine/lab_stdio.py)通过 `socketpair` 和继承描述符通信。[Kimodo 安装器](../../agent/sandbox/production/locomotion/install.py)还检查文件所有者、写权限和解释器。原生 Windows 即使能安装 bpy，也无法直接通过这套检查。

在 WSL/Linux 的普通账户执行。先记录发行版、CPU 架构、glibc、内存和磁盘。下列命令只探测最小命名空间。若失败，记录错误，继续不依赖引擎的工作。不要通过特权容器、关闭沙箱或开放任意脚本执行来绕过。

```sh
uname -m
getconf GNU_LIBC_VERSION
command -v bwrap
command -v ffmpeg
command -v ffprobe
bwrap --die-with-parent --new-session --unshare-all --cap-drop ALL \
  --ro-bind /usr /usr --dev /dev --proc /proc --tmpfs /tmp \
  --symlink usr/lib /lib --symlink usr/lib64 /lib64 -- /usr/bin/true
```

示例假定发行版的 `/lib` 和 `/lib64` 位于合并后的 `/usr` 下。其他布局先核实动态加载器，再用发行版对应路径。这个检查不验证真实引擎的动态库、字体、工作目录、离线模型、音视频编码器和资源上限。

### B. Blender、Lab 与工程交换

按 [P9 的安装与配置](P9.md#一次性安装本地执行环境)在**单独的测试目录**建立 `runtime`、`lab`、`exchange`、已核验的上游归档与 `assets`。保留 `ROOT`。安装时使用 独立的 uv 环境，建议在单独的 Bash 会话运行 P9 安装段。运行下方项目前，回到使用项目配置的会话，检查 `UV_NO_CONFIG`、`UV_PYTHON_INSTALL_DIR` 没有误指其他安装目录。

本期已用的组合是 bpy 5.3.1、CPython 3.13.18、mcp 2.4.1、FastMCP 4.2.11、OpenAI 3.76.1、Three.js 0.188.0。各组件运行环境不同，版本以对应锁文件为准。查过 [bpy 发布文件](https://pypi.org/project/bpy/5.3.1/#files)，有 CPython 3.13 的 Linux x86-64 wheel。WSL ARM64 不应照搬 x86-64 的判断。

```sh
# 仅当 ROOT 已指向专门建立的测试目录
set -eu
: "${ROOT:?Set ROOT to the disposable Studio runtime}"
test -f "$ROOT/lab.tar.gz"
test -x "$ROOT/runtime/bin/python"
uv run --no-sync python -m tests.manual.studio_lab_probe "$ROOT"
```

期望通过工具发现、56 骨检查、三帧渲染、损坏中帧后恢复和像素核对。旧归档原版可单独以 `--upstream` 对照。P9 当时的 SDK 2 适配版能运行，原样归档在工具发现前失败。升级时以最新上游重验，保留审批、隔离、范围和进度回执。参考 [Lab 验收](P9-EVIDENCE.md)。USD/OTIO 还要从实际工程独立重开，不能用文本输出替代。

### C. Kimodo 的 Linux x86-64 CPU 环境

**按平台使用各自的锁文件。** macOS arm64 用 [requirements.lock](../../agent/sandbox/production/locomotion/requirements.lock)，Linux x86-64 用 [linux-x86_64.lock](../../agent/sandbox/production/locomotion/linux-x86_64.lock)。[安装器](../../agent/sandbox/production/locomotion/install.py)按操作系统和架构选锁，其他平台直接拒绝。运行门禁和发行标记使用同一份锁，引擎摘要覆盖全部锁。

- 两份锁的版本一致，只有 Linux 的 torch 是[官方 CPU 索引](https://download.pytorch.org/whl/cpu/torch/)的 `2.16.0+cpu`。macOS 锁不能用于 Linux：PyPI 的 torch 会要求锁里没有的 CUDA、NVIDIA 和 Triton 包，`uv pip check` 会失败。不要跳过检查或手动补 GPU 包。
- [ANTLR 4.9.3](https://pypi.org/project/antlr4-python3-runtime/4.9.3/#files)只有源码包。推理环境不能直接套用 P9 的全二进制安装策略。
- 创建环境前先删除 uv 的解释器别名，否则环境看似就绪，进沙箱却无法启动。步骤见 [P10A](P10A.md#准备运行环境)。B 节的 `runtime`、`lab`、`exchange` 也适用。
- Linux ARM64、macOS x86-64 和 GPU 没有锁，需要各自验收后再加。

2026-12-24 已在 WSL 2 的一次性目录完成安装、校验和真实采样，耗时与余量见 [P10A](P10A.md#准备运行环境)。换机器仍要重跑下面的检查，不能只看页面上的 `locomotion` 标志。GPU 加速单独验收。

按 [P10A 安装说明](P10A.md#准备运行环境)取源、校验官方权重和统计量。使用 [Kimodo SOMA-RP v1.2](https://huggingface.co/nvidia/Kimodo-SOMA-RP-v1.2) 时复查许可。按当时的数值方案无需下载额外的受限文本编码器。用专用测试目录，确认 `runs` 存在。下面的 `TEST_ROOT` 必须指向该目录，不能与日常 API 共用。

```sh
# MultiRAG 根目录，另开测试 shell
set -eu
: "${TEST_ROOT:?Set TEST_ROOT to the disposable Studio runtime}"
test -f "$TEST_ROOT/locomotion/release"
test -x "$TEST_ROOT/inference/bin/python"
mkdir -p -m 700 "$TEST_ROOT/runs"
uv pip check --no-config --python "$TEST_ROOT/inference/bin/python"
export STUDIO_KIMODO_ROOT="$TEST_ROOT"
export STUDIO_BLENDER_ROOT="$TEST_ROOT"
export STUDIO_TEST_INTERCHANGE=1
uv run --no-sync python -m pytest -q -rs tests/unit/test_studio_locomotion.py
```

[真实采样测试](../../tests/unit/test_studio_locomotion.py)应实际执行并通过。安装失败、缺少开关、测试跳过或使用预设时，记录为 AI 走位未验。允许继续做 BVH、手改、动作库、候选对比和独立的 Blender 校验。不要把这些替代入口当成模型调用。

## 5. 最后接服务和真实模型

1. 按[服务与运行](../development.md#服务与运行)、[数据库迁移](../database-migration.md)和[测试环境](../../tests/README.md)准备授权的本机开发库、测试库、对象存储、队列和必要资源。隔离集成可在上面的测试 shell 中执行下列命令。测试资源与真实项目分开。

```sh
REQUIRE_SERVICES=1 make integration INTEGRATION_WORKERS=0 \
  TESTS="tests/integration/test_studio_production.py tests/integration/test_studio_blocking.py"
```

2. 日常开发在新 shell 用独立引擎目录和当前机器配置。[配置覆盖](../development.md#配置与资源)涉及整个顶层 section，调整 `configs/local.service_conf.yaml` 前检查现有配置。先核对数据库目标和迁移范围，已就绪时可用 `docker/launch_backend_service.sh multirag` 只启动 API。初始化和升级按迁移指南单独操作。不要启动无关 worker。不能把旧机器的端口、登录、付费额度或权限直接复制过来。
3. Web 的 `.env.local` 指向真实 API 根地址。若本机监听 8123，使用 `VITE_API_BASE_URL=http://127.0.0.1:8123`，不加 `/api/v1`。运行 `npm run dev`。上次 Web 使用 5173。用 `GET /api/v1/system/healthz` 检查 API，再用已登录账户访问 `/creative`、`GET /api/v1/creative/capabilities` 和目标项目的 `GET /api/v1/creative/projects/{project_id}/performance`。区分未登录、租户未开通、没有授权角色、没有可用 Skill 和引擎不完整。
4. 对照 [P9 配置](P9.md#配置与撤回)为测试副本单独设置 `creative_studio` 的项目、规划、制作、技能、角色与 `blender_root`，以及 `skill_use` 的发现与激活。使用当地租户、所有者、项目、技能空间和可选工具的模型注册。P8 安装并激活[表演](../../examples/studio/lan-performance/SKILL.md)、[运镜](../../examples/studio/camera-arc/SKILL.md)、[接触](../../examples/studio/grounded-acting/SKILL.md)中所需版本。引擎按授权摘要和角色配置工作，不能依赖「岚」这个名字。
5. 先做「拾星 · 双镜练习」预设回归。验证授权和出站范围后，再走真实指令 → 固定技能 → MCP → 数值推理 → 可编辑提案 → 渲染确认 → 采纳与重开。重连先查原任务。GPT 只解释意图和选择参数，Kimodo 生成受约束步态，Blender 执行制作。新模型、视觉素材、音轨和外部视频能力分别检查，Seedance 尚无成功证据。
6. 场次与动作共用 24 fps 的镜内帧。第一镜从右脚起步走 80 厘米，第二镜停稳后左手托起星仪。原版触碰 32、托起 37，改稿版分别 38、43。按 [P10A 实测](P10A-EVIDENCE.md)复核 22 帧差异、切点、约束和机位。新平台比较可解释的轨道、时码、像素与误差，不能要求不同硬件重渲的字节完全相同。
7. 若一条链路失败，保留第一处失败的阶段、版本、平台、用例、实际退出码与脱敏日志。停止对应新派发，先查旧回执或保留候选。需要回退时撤销对应能力、保留历史工程，切回已验证运行目录。没有对应证据时不重试付费请求。

## 6. Git 之外的资料

仓库有角色、代码、固定 Skill 样本、锁和回归。数据库中的私人项目、实际审批、供应商密钥、服务配置、运行环境、模型权重、下表的二进制交付件**不随推送同步**。无需复制旧机数据库即可用新项目测试。需要比对原件时，通过用户允许的私有渠道转移。先检查校验值，再解压。原始角色源件包包含生成脚本，查看文件或审片不要求执行脚本。

| 私有文件 | 用途 | SHA-256 |
| --- | --- | --- |
| `Lan-source-kit.zip` | P9 角色源件、绑定、基础 GLB 与 Blender 工程 | `d09c5fc36e0fdd3a2c40e0db4a769762da105be293844f0b9ad34ee936578af4` |
| `Lan-Studio-checked.zip` | P9 20 秒四镜与片尾、场景和剪辑交换 | `27572756f9665d96967503a8759d9069a973f1a5b878d8c3a96e7533c13f65e4` |
| `Lan-P10A-Kit.zip` | P10A 双镜 10 秒、A/B、离线审片、BVH、技能、界面与读回数据 | `d4d93e890aea1f3181e00c83851b2e076828d1b2f53e08f9f91ef812f763a2a6` |

Windows PowerShell 可在放置以上三份文件的目录运行下面的命令。解压工程后保留相对目录，`Lan-Review.html` 可独立查看。在对应工具中检查每镜 `Scene.blend` 和 `Scene.glb`，再从根目录打开 `Sequence.usda` 和 `Edit.otio`。单独导入电影文件只能恢复视频素材。

```powershell
Get-FileHash -Algorithm SHA256 -Path .\Lan-source-kit.zip, .\Lan-Studio-checked.zip, .\Lan-P10A-Kit.zip
```

交接结果按「两个完整 SHA、操作系统与架构、依赖和模型版本、单一迁移头、已跑命令和跳过项、供应商实际请求、MCP 回执、素材读回、待办」记录。结果更新到[总进度](ROADMAP.md)和对应分期证据。用户自行完成合并与 GitHub 推送。
