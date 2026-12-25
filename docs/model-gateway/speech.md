# 网关语音转写接入

写给通过网关调用语音转写的人。先在控制台「模型」找到可调用的模型，复制调用名，并设置环境变量 `GATEWAY_URL`（数据面根地址，不含 `/v1`）和 `GATEWAY_API_KEY`。**下面的示例会向上游发出真实请求，按录音时长计费。**

网关把请求和应答原样转给模型的厂商，只替换模型名。能用哪些参数、返回什么，以厂商为准；网关不替调用方断句，也不补时间戳。厂商的能力核对于 2026-12-25，依据[语音转写指南](https://developers.openai.com/api/docs/guides/speech-to-text)、[转写接口参考](https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions/methods/create)和[停用列表](https://developers.openai.com/api/docs/deprecations)。文字转语音见[语音合成](README.md#语音合成v1audiospeech)。

## 先看模型能在哪里调用

```bash
curl --fail-with-body "$GATEWAY_URL/v1/models" \
  -H "Authorization: Bearer $GATEWAY_API_KEY"
```

语音转写模型的 `architecture.modality` 是 `audio->transcription`。再看两个字段：

| 字段 | 含义 |
|---|---|
| `endpoints` | 能调用它的地址。`/v1/audio/transcriptions` 收录好的文件，`/v1/realtime` 收正在说的话。用错地址返回 400 `model_endpoint_mismatch` |
| `shutdown_date` | 厂商停用它的日期。`null` 表示没有查到公布的日期，不表示不会停用。日期过后网关照常转发，由厂商拒绝 |

## 选模型

| 模型 | 录音的 `response_format` | 时间信息 | 停用日期 |
|---|---|---|---|
| `gpt-transcribe` | `json`、`text` | 录音接口不返回；实时会话开语音检测时有每段的起止事件 | 未公布 |
| `gpt-live-transcribe` | 不收录音，只有实时会话 | 不返回，也不支持语音检测 | 未公布 |
| `whisper-1` | `json`、`text`、`srt`、`verbose_json`、`vtt` | `verbose_json` 有分段或逐词时间，`srt` 和 `vtt` 是现成的字幕 | 2027-02-26 |
| `gpt-4o-transcribe-diarize` | `json`、`text`、`diarized_json` | `diarized_json` 的每段有起止时间和说话人 | 2027-02-26 |
| `gpt-4o-transcribe`、`gpt-4o-mini-transcribe` | `json` | 不返回 | 2027-02-26 |

- 模型不支持的格式由厂商返回 400，网关原样转回。例如对 `gpt-transcribe` 要 `verbose_json` 或 `srt`，得到 `unsupported_value`。它的 `text` 在接口参考里没有写，厂商的报错信息写明可用。
- 表里的模型要先由管理员登记，并授权给你的 Key，才会出现在模型列表里。
- 其他厂商的模型支持哪些格式，看各自的文档。

## 转写录音

```bash
curl --fail-with-body "$GATEWAY_URL/v1/audio/transcriptions" \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  --form-string 'model=gpt-transcribe' -F 'file=@speech.wav'
```

需要时间戳时用 `whisper-1`。`timestamp_granularities[]` 可以是 `segment`、`word`，或两个都传，只在 `verbose_json` 下有效：

```bash
curl --fail-with-body "$GATEWAY_URL/v1/audio/transcriptions" \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  --form-string 'model=whisper-1' -F 'file=@speech.wav' \
  --form-string 'response_format=verbose_json' \
  --form-string 'timestamp_granularities[]=segment'
```

返回里的 `segments` 每项有 `start`、`end`（秒）和 `text`。直接要字幕文件就把 `response_format` 设为 `srt` 或 `vtt`。

**时间戳目前没有长期的替代。** `whisper-1` 和 `gpt-4o-transcribe-diarize` 都在 2027-02-26 停用，厂商给的替代是 `gpt-transcribe` 和 `gpt-live-transcribe`，录音接口都不返回时间。OpenAI 支持账号 2026-12-13 [在论坛答复](https://community.openai.com/t/1413456)：需要逐词时间、SRT 或 VTT 的先继续用 `whisper-1`，其余能力没有确定的时间表。

用 `gpt-4o-transcribe-diarize` 时，录音超过 30 秒必须传 `chunking_strategy`，例如 `auto`。

## 实时转写

`/v1/realtime?intent=transcription` 是 WebSocket，协议是 OpenAI Realtime API 的转写会话。音频为 24 kHz、单声道、16 位 PCM。模型名写在 `session.update` 里。厂商建议只在现场音频或需要长连接时用实时会话，录好的文件走录音接口。

### 语音检测

`turn_detection` 决定一段话在哪里结束：

| 取值 | 行为 |
|---|---|
| `null` | 不检测，由调用方发 `input_audio_buffer.commit` 分段。`gpt-live-transcribe` 只能用这个 |
| `{"type": "server_vad"}` | 按静音长度分段，可调 `silence_duration_ms`、`prefix_padding_ms` 和 `threshold` |
| `{"type": "semantic_vad"}` | 由模型判断一句话有没有说完，可调 `eagerness` |

省略时，支持语音检测的模型默认用 `server_vad`，所以 `gpt-live-transcribe` 要明确传 `null`。生效的设置在 `session.updated` 事件里。**静音长度请明确写出来**：文档写的默认值是 500 毫秒，2026-12-25 实际返回的是 200 毫秒。

### 时间事件

开着语音检测时，每段话有两个带时间的事件，用 `item_id` 与这段的文字对应：

| 事件 | 字段 | 从哪里算到哪里 |
|---|---|---|
| `input_audio_buffer.speech_started` | `audio_start_ms` | 从会话收到的第一个音频算起，**包含** `prefix_padding_ms`（默认 300），比真正开口早 |
| `input_audio_buffer.speech_stopped` | `audio_end_ms` | 同上，**包含**检测用的静音长度，比真正说完晚 |

所以开口时间约为 `audio_start_ms + prefix_padding_ms`，说完时间约为 `audio_end_ms - silence_duration_ms`。

下面的例子把 `speech.wav` 按说话的速度送进会话，打印每段的起止秒数和文字：

```python
import asyncio
import base64
import os
import wave

from openai import AsyncOpenAI

PADDING_MS, SILENCE_MS = 300, 350
DETECTION = {"type": "server_vad", "prefix_padding_ms": PADDING_MS, "silence_duration_ms": SILENCE_MS}
TENTH_OF_A_SECOND = 4800  # 24 kHz、单声道、16 位


async def main() -> None:
    client = AsyncOpenAI(api_key=os.environ["GATEWAY_API_KEY"], base_url=os.environ["GATEWAY_URL"].rstrip("/") + "/v1")
    with wave.open("speech.wav") as sound:
        assert (sound.getframerate(), sound.getnchannels(), sound.getsampwidth()) == (24000, 1, 2)
        audio = sound.readframes(sound.getnframes())
    audio += bytes(TENTH_OF_A_SECOND * 10)  # 结尾补一秒静音，最后一段才会结束
    spans: dict[str, list[int]] = {}

    async with client.realtime.connect(extra_query={"intent": "transcription"}) as session:
        await session.session.update(
            session={"type": "transcription", "audio": {"input": {"transcription": {"model": "gpt-transcribe"}, "turn_detection": DETECTION}}}
        )

        async def speak() -> None:
            for at in range(0, len(audio), TENTH_OF_A_SECOND):
                piece = audio[at : at + TENTH_OF_A_SECOND]
                await session.input_audio_buffer.append(audio=base64.b64encode(piece).decode())
                await asyncio.sleep(0.1)
            while spans:  # 等还没转写完的段落
                await asyncio.sleep(0.1)
            await session.close()

        speaking = asyncio.create_task(speak())
        async for event in session:
            if event.type == "input_audio_buffer.speech_started":
                spans[event.item_id] = [event.audio_start_ms + PADDING_MS]
            elif event.type == "input_audio_buffer.speech_stopped":
                spans[event.item_id].append(event.audio_end_ms - SILENCE_MS)
            elif event.type == "conversation.item.input_audio_transcription.completed":
                start, end = spans.pop(event.item_id)
                print(f"{start / 1000:.2f} - {end / 1000:.2f}  {event.transcript}")
            elif event.type == "conversation.item.input_audio_transcription.failed":
                spans.pop(event.item_id, None)
                print("这一段没有转写成功：", event.error.message)
            elif event.type == "error":
                speaking.cancel()
                raise RuntimeError(event.error.message)


asyncio.run(main())
```

**用它做字幕前先知道这些。** 厂商没有推荐用这些事件做字幕时间，它们本来是给实时对话判断轮次的。2026-12-25 用一段 17.3 秒、5 句话、时间已知的英文合成语音经网关实测 `gpt-transcribe`：

| 设置 | 分段结果 |
|---|---|
| `server_vad`，静音 200 毫秒 | 7 段：每句都分开，逗号处的停顿也被切开 |
| `server_vad`，静音 350 或 500 毫秒 | 4 段：间隔只有 0.3 秒的两句并成一段 |
| `semantic_vad` | 3 段：连续三句并成一段 |

- 按上面的算法修正后，`server_vad` 的起止时间与真实时间相差约 0.1 秒以内。
- 它按停顿切分，不按句子切分。
- 长录音、背景音乐、噪声和中文没有测过。把 177 秒录音一次发给 `gpt-live-transcribe` 时，它只转写了前 34 秒，没有报错。

## 排查

| 现象 | 原因和处理 |
|---|---|
| 400 `model_endpoint_mismatch` | 模型不在这个地址上，换成模型列表里 `endpoints` 列出的地址 |
| 400 `unsupported_value` | 厂商拒绝了这个参数值，常见的是格式不受支持，见「选模型」 |
| 403 `model_not_allowed`、404 `model_not_found` | Key 没有这个模型的权限，或管理员没有登记、没有开放它。以 `GET /v1/models` 的结果为准 |
| 413 `request_too_large` | 录音超过网关的上限（默认 128 MiB）。OpenAI 自己的上限是 25 MB |
| 实时会话收不到 `speech_started` | 没有开语音检测，或模型不支持，见「语音检测」 |

凭据写法、关闭码、计费和网关侧的限制见 README 的[语音转写](README.md#语音转写v1audiotranscriptions)和[实时转写](README.md#实时转写v1realtime)。
