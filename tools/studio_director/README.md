# 在 GameDirector 复核 Studio 剪辑

本目录是离线验收入口。已验证的 Studio 交付包是唯一输入。默认沿用工程的运镜、变焦、骨骼和道具，按源帧读取光轨。可单独选一段重放，或用固定正面机位看完整肢体动作。三种方式均不回写 Studio。没有标题或混音，Three 的预演灯和 Cycles 的面积灯也有差异。

## 准备

用后端 Python 环境在仓库根目录执行。需要本机安装 [GameDirector](https://github.com/Sttrevens/GameDirector/releases/tag/v0.1.0) 的对应平台发行版，设置 `GD9` 为其解压目录的绝对路径。用 `"$GD9/bin/gd" contract --json` 复核实际契约。当前验证了 1.2。以下示例另需 `ZIP` 指向自己的 Studio 工程包，`HASH` 填交付详情面板的完整 SHA-256。

```sh
umask 077
export GD9
export WORK="$(mktemp -d)"
export PLAYWRIGHT_BROWSERS_PATH="$WORK/native"
export GAMEDIRECTOR_NODE_MODULES="$WORK/node_modules"
npm install --prefix "$WORK" --ignore-scripts --no-audit --no-fund three @needle-tools/three-animation-pointer playwright
"$WORK/node_modules/.bin/playwright" install chromium --only-shell
python -m tools.studio_director.stage "$ZIP" --sha256 "$HASH" --modules "$WORK/node_modules" --out "$WORK/game"
```

仅在自己可控的离线环境运行。不要用任意外来 ZIP 或把工作目录设为用户主目录。脚本只会按固定文件名复制已核对摘要的 GLB、适配器、[指针动画插件](https://github.com/needle-tools/three-animation-pointer) 与许可，并生成清单、只读时间表和镜头参数。外联资源和不支持的必需扩展会被拒绝。游戏根目录不要放置凭证。

## 复核

按 [Three 服务端入口](https://github.com/Sttrevens/GameDirector/blob/main/packages/gamedirector-three/server.mjs) 启动临时回环服务，限定在本机独立环境。若有对应 .NET 运行时，可以直接使用 `dotnet`。本次 macOS ARM64 使用发行包自带的独立执行文件。它已内置运行时，桥接器仍按 `dotnet gd.dll` 的形式发起两个子命令。以下可选步骤仅给这个进程设置目录，限定这两个命令，保留官方编译和校验。

```sh
mkdir -m 700 "$WORK/cmd"
cat > "$WORK/cmd/dotnet" <<'END'
#!/bin/sh
set -eu
case "$1" in "$GD9/bin/gd.dll") shift;; *) exit 3;; esac
case "$1" in contract|compile) exec "$GD9/bin/gd" "$@";; *) exit 4;; esac
END
chmod 700 "$WORK/cmd/dotnet"
```

```sh
mkdir "$WORK/home" "$WORK/tmp"
env -i GD9="$GD9" HOME="$WORK/home" TMPDIR="$WORK/tmp" PATH="$WORK/cmd:$PATH" \
  DOTNET_CLI_TELEMETRY_OPTOUT=1 PLAYWRIGHT_BROWSERS_PATH="$PLAYWRIGHT_BROWSERS_PATH" \
  GAMEDIRECTOR_NODE_MODULES="$GAMEDIRECTOR_NODE_MODULES" \
  node "$GD9/three/server.mjs" --cli "$GD9/bin/gd.dll" --port 48552 --game-root "$WORK/game" \
  --adapter "$WORK/game/adapter" --three-root "$WORK/node_modules/three" &
BRIDGE=$!
```

等待该进程打印 endpoint。下面按 20 秒、24 fps、960 × 540 示范。改动时长后用 `adapter/clock.json` 的 count 减 1 作末帧。保持交付包的原始宽高比。

```sh
URL=http://127.0.0.1:48552
TL="$WORK/game/timeline.json"
"$GD9/bin/gd" validate "$TL" --endpoint "$URL" --width 960 --height 540
"$GD9/bin/gd" measure "$TL" --frames 0-479 --fps 24 --width 960 --height 540 --out "$WORK/measure" --endpoint "$URL" > "$WORK/measured.json"
"$GD9/bin/gd" take "$TL" --fps 24 --width 960 --height 540 --keep-frames --out "$WORK/take" --endpoint "$URL"
"$GD9/bin/gd" review "$WORK/take" > "$WORK/review.json"
python -m tools.studio_director.compare "$WORK/game" "$WORK/measure" "$WORK/take"
kill "$BRIDGE"
```

重放第七秒时在新目录重新执行 stage，加 `--start 144 --end 168`，用新目录启动服务，执行 measure，区间改为 `0-23`。再在原 compare 命令附上 `--replay 新游戏目录 新测量目录`。范围是零基、左闭右开，gd measure 的末帧是包含在内的。两次运行应共用渲染设备和环境。compare 校对两次独立运行的原始 PNG、相机、姿势边界、时间、编译清单和成片摘要，不承诺跨 GPU 得到相同像素。

`--check-view` 会单独生成固定的正面校对机位，时间线标识和清单版本均有 `-check` 后缀。固定机位不跟随根运动，超出取景范围仍会被报告。不要拿校对结果覆盖原机位的复核记录。[上游构图规则](https://github.com/Sttrevens/GameDirector/blob/main/docs/review/README.md) 每秒取样。画面涉及人物与道具时，包围框越界也会报错。请保留 review 退出码与 findings，结合逐帧 measure 和成片判断。take 的 Verified 只表明捕获验证通过。
