#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端转写：音视频 -> 带时间戳的中文文字稿（输出格式与本地版完全一致）。

用法:
    python3 transcribe_cloud.py <音视频文件> <输出txt> [provider]
    python3 transcribe_cloud.py --selftest [provider]      # 只验证 key 和连通性

provider: siliconflow | groq    （省略时读环境变量 ASR_PROVIDER，再缺省 siliconflow）

设计要点:
  1. 用 PyAV 解码音频（不需要 ffmpeg），按「能量最低点」切块，每块约 90 秒。
     切点落在静音处，避免把一句话劈成两半。
  2. Groq 走 verbose_json，能拿到按语音活动切好的段 + 每段真实起止秒数（时间戳准）。
     硅基流动的接口只返回 {"text": "..."}，没有任何时间信息，只能按字数比例估算。
  3. 失败重试 + 指数退避；彻底失败时以非 0 退出，由 pipeline 回退到本地 whisper。

环境变量:
    SILICONFLOW_API_KEY / GROQ_API_KEY   见根目录 .env
    ASR_CHUNK_SEC=90     每块目标秒数
    ASR_MAX_SEC=3600     单文件最长秒数（接口硬限制 1 小时）

依赖: av (PyAV)、numpy、requests —— 本机 /usr/local/bin/python3 均已具备
"""
import io
import os
import re
import sys
import time
import json
import unicodedata

import numpy as np
import av
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PROVIDERS = {
    "siliconflow": {
        "url": "https://api.siliconflow.cn/v1/audio/transcriptions",
        "model": "FunAudioLLM/SenseVoiceSmall",
        "key_env": "SILICONFLOW_API_KEY",
        "name": "硅基流动 SenseVoiceSmall",
    },
    "groq": {
        "url": "https://api.groq.com/openai/v1/audio/transcriptions",
        "model": "whisper-large-v3-turbo",
        "key_env": "GROQ_API_KEY",
        "name": "Groq whisper-large-v3-turbo",
        # Groq 支持 verbose_json：能拿到按语音活动切好的段，每段自带起止秒数。
        # 硅基流动只回 {"text": "..."}，没有任何时间信息，只能按字数估算。
        "verbose": True,
    },
}

SAMPLE_RATE = 16000
CHUNK_SEC = int(os.environ.get("ASR_CHUNK_SEC", "90"))
MAX_SEC = int(os.environ.get("ASR_MAX_SEC", "3600"))
SEARCH_BACK = 20   # 在目标切点前多少秒内找静音
MP3_BITRATE = 48000


# ---------------------------------------------------------------- .env 读取
def load_env():
    """极简 .env 解析：KEY=VALUE，忽略注释和空行，不覆盖已有环境变量。"""
    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and v and not os.environ.get(k):
                os.environ[k] = v


# ---------------------------------------------------------------- 音频处理
def decode_mono16k(path):
    """解码任意音视频为 16k 单声道 int16 PCM。"""
    with av.open(path) as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            raise RuntimeError(f"文件里没有音频轨: {path}")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        pieces = []
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                pieces.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            pieces.append(out.to_ndarray().reshape(-1))
    if not pieces:
        raise RuntimeError("解码后没有拿到任何音频数据")
    return np.concatenate(pieces).astype(np.int16)


def find_cut(pcm, start_sample, target_sample):
    """在 [target-SEARCH_BACK, target] 区间里找能量最低的 20ms 位置作为切点。"""
    hop = int(SAMPLE_RATE * 0.02)
    lo = max(start_sample + hop * 5, target_sample - SEARCH_BACK * SAMPLE_RATE)
    hi = min(len(pcm), target_sample)
    if hi - lo < hop * 3:
        return min(target_sample, len(pcm))
    seg = pcm[lo:hi].astype(np.float32)
    n = (len(seg) // hop) * hop
    if n == 0:
        return min(target_sample, len(pcm))
    frames = seg[:n].reshape(-1, hop)
    rms = np.sqrt((frames ** 2).mean(axis=1))
    # 轻微平滑，避免单个毛刺点被当成静音
    if len(rms) >= 3:
        rms = np.convolve(rms, np.ones(3) / 3, mode="same")
    return lo + int(np.argmin(rms)) * hop


def plan_chunks(pcm):
    """按目标长度切块，切点尽量落在静音处。返回 [(start_sample, end_sample)]。"""
    total = len(pcm)
    target = CHUNK_SEC * SAMPLE_RATE
    chunks, start = [], 0
    while start < total:
        if total - start <= target * 1.25:
            chunks.append((start, total))
            break
        cut = find_cut(pcm, start, start + target)
        if cut <= start:
            cut = min(start + target, total)
        chunks.append((start, cut))
        start = cut
    return chunks


def encode_mp3(pcm):
    """把一段 PCM 编码成 mp3 字节流（内存里完成，不落盘）。"""
    buf = io.BytesIO()
    with av.open(buf, mode="w", format="mp3") as container:
        stream = container.add_stream("libmp3lame", rate=SAMPLE_RATE, layout="mono")
        stream.bit_rate = MP3_BITRATE
        frame_size = 1152  # libmp3lame 固定帧长
        for i in range(0, len(pcm), frame_size):
            piece = pcm[i:i + frame_size]
            if len(piece) < frame_size:
                piece = np.pad(piece, (0, frame_size - len(piece)))
            frame = av.AudioFrame.from_ndarray(
                piece.reshape(1, -1).astype("<i2"), format="s16", layout="mono"
            )
            frame.sample_rate = SAMPLE_RATE
            frame.pts = i
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    return buf.getvalue()


# ---------------------------------------------------------------- 网络
def call_api(cfg, api_key, mp3_bytes, filename="chunk.mp3"):
    """上传一块音频，返回转写文本。带 3 次重试。"""
    headers = {"Authorization": f"Bearer {api_key}"}
    last_err = None
    for attempt in range(1, 4):
        try:
            resp = requests.post(
                cfg["url"],
                headers=headers,
                files={"file": (filename, mp3_bytes, "audio/mpeg")},
                data={"model": cfg["model"]},
                timeout=240,
            )
            if resp.status_code == 200:
                return (resp.json().get("text") or "").strip()
            body = resp.text[:300]
            if resp.status_code in (401, 403):
                raise RuntimeError(f"密钥无效或无权限 (HTTP {resp.status_code}): {body}")
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}: {body}"
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"接口报错 (HTTP {resp.status_code}): {body}")
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(2 ** attempt)
    raise RuntimeError(f"重试 3 次仍失败: {last_err}")


def call_api_verbose(cfg, api_key, mp3_bytes, filename="chunk.mp3"):
    """走 verbose_json 拿「带真实时间戳的分段」。

    返回 [(start_sec, end_sec, text), ...]，时间是**相对这一块音频**的秒数，
    调用方加上块的起始偏移就是绝对时间。

    比「整块纯文本 + 按字数比例估算」准得多：实测和本地 sherpa 的结果几乎逐句对齐。
    注意：给 whisper 加「请加标点」的 prompt 虽然能出标点，但会让分段塌成一整段
    （时间戳全丢），所以这里**故意不加 prompt**——分段本身就充当了句读。
    """
    headers = {"Authorization": f"Bearer {api_key}"}
    data = {
        "model": cfg["model"],
        "response_format": "verbose_json",
        "timestamp_granularities[]": "segment",
    }
    last_err = None
    for attempt in range(1, 4):
        try:
            resp = requests.post(
                cfg["url"], headers=headers,
                files={"file": (filename, mp3_bytes, "audio/mpeg")},
                data=data, timeout=240,
            )
            if resp.status_code == 200:
                segs = resp.json().get("segments") or []
                out = []
                for s in segs:
                    t = clean_text((s.get("text") or "").strip())
                    if not t:
                        continue
                    try:
                        a = float(s.get("start") or 0)
                        b = float(s.get("end") or a)
                    except (TypeError, ValueError):
                        continue
                    out.append((a, max(b, a), t))
                return out
            body = resp.text[:300]
            if resp.status_code in (401, 403):
                raise RuntimeError(f"密钥无效或无权限 (HTTP {resp.status_code}): {body}")
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}: {body}"
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"接口报错 (HTTP {resp.status_code}): {body}")
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(2 ** attempt)
    raise RuntimeError(f"重试 3 次仍失败: {last_err}")


# ---------------------------------------------------------------- 工具
def fmt(sec):
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ---------------------------------------------------------------- 文本后处理
try:
    import opencc
    _T2S = opencc.OpenCC("t2s").convert
except Exception:
    _T2S = None

KEEP_PUNCT = set("，。！？、；：…—·《》“”‘’（）,.!?;:\"'()<>-")
SENT_END = set("。！？!?…")


def clean_text(s):
    """去掉 SenseVoice 混进来的表情符号/音乐标记（🎼 😊 等），压掉多余空白。"""
    if _T2S:
        s = _T2S(s)
    s = " ".join(s.split())
    out = []
    for ch in s:
        if ch in KEEP_PUNCT:
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N") or cat in ("Zs",):
            out.append(ch)
    return "".join(out).strip()


def split_sentences(text, maxlen=60):
    """按句末标点切成句；过长的句子再按逗号/顿号贪心切，保证每行不至于太长。"""
    if not text:
        return []
    raw = re.findall(r"[^。！？!?…]*[。！？!?…]+|[^。！？!?…]+$", text)
    sents = []
    for piece in raw:
        piece = piece.strip()
        if not piece:
            continue
        if len(piece) <= maxlen:
            sents.append(piece)
            continue
        buf = ""
        for part in re.findall(r"[^，、；,;]*[，、；,;]*", piece):
            if not part:
                continue
            if buf and len(buf) + len(part) > maxlen:
                sents.append(buf)
                buf = part
            else:
                buf += part
        if buf:
            sents.append(buf)
    return [s for s in sents if s.strip()]


def emit_sentences(text, seg_start, seg_end, maxlen=60):
    """把一块的纯文本切成句，并按字数比例分配时间戳（接口不给时间信息，只能这么估）。"""
    sents = split_sentences(text, maxlen)
    if not sents:
        return []
    total_chars = sum(len(s) for s in sents) or 1
    span = max(seg_end - seg_start, 0.1)
    out, cursor = [], seg_start
    for s in sents:
        share = span * (len(s) / total_chars)
        end = min(cursor + share, seg_end)
        out.append(f"[{fmt(cursor)} -> {fmt(end)}] {s}")
        cursor = end
    return out


def resolve_provider(argv_provider=None):
    name = argv_provider or os.environ.get("ASR_PROVIDER") or "siliconflow"
    name = name.strip().lower()
    if name in ("local", "本地", "offline"):
        # 这是「本地引擎」的配置值，不是云端服务名。以前会报「未知 provider: local」，
        # 让人以为云端挂了，其实是压根没开云端。
        raise SystemExit(
            "当前转写引擎配的是「本地离线」（local），这个脚本只跑云端。\n"
            "本机能离线转写，不受影响；要测云端就指定引擎：\n"
            "  python3 scripts/transcribe_cloud.py --selftest siliconflow\n"
            "  python3 scripts/transcribe_cloud.py --selftest groq"
        )
    if name == "auto":
        name = "siliconflow"      # auto 的先试目标
    if name not in PROVIDERS:
        raise SystemExit(f"未知 provider: {name}（可选: {', '.join(PROVIDERS)}）")
    cfg = dict(PROVIDERS[name])
    cfg["id"] = name
    key = os.environ.get(cfg["key_env"], "").strip()
    if not key:
        raise SystemExit(
            f"没找到 {cfg['key_env']}。\n"
            f"请把它填到 {os.path.join(ROOT, '.env')} 里再跑。"
        )
    return cfg, key


def selftest(cfg, key):
    """用一段 2 秒正弦音验证 key / 连通性，不消耗真实音频。"""
    print(f"provider : {cfg['id']} ({cfg['name']})")
    print(f"model    : {cfg['model']}")
    print(f"endpoint : {cfg['url']}")
    print(f"key      : 已读取（长度 {len(key)}，前缀 {key[:4]}***）")
    t = np.arange(int(SAMPLE_RATE * 2), dtype=np.float32)
    tone = (np.sin(2 * np.pi * 440 * t / SAMPLE_RATE) * 3000).astype(np.int16)
    print("上传 2 秒测试音 ...", flush=True)
    t0 = time.time()
    text = call_api(cfg, key, encode_mp3(tone), "selftest.mp3")
    print(f"✅ 连通，耗时 {time.time()-t0:.1f}s，返回: {text!r}")
    print("（返回空字符串是正常的：纯正弦音没有人声）")


# ---------------------------------------------------------------- 主流程
def main():
    load_env()
    args = [a for a in sys.argv[1:]]

    if "--selftest" in args:
        args.remove("--selftest")
        cfg, key = resolve_provider(args[0] if args else None)
        selftest(cfg, key)
        return

    if len(args) < 2:
        print(__doc__)
        sys.exit(1)

    media, out_path = args[0], args[1]
    cfg, key = resolve_provider(args[2] if len(args) > 2 else None)

    t0 = time.time()
    print(f"[{time.strftime('%H:%M:%S')}] 引擎: {cfg['name']}", flush=True)
    print(f"[{time.strftime('%H:%M:%S')}] 解码音频 {os.path.basename(media)} ...", flush=True)
    pcm = decode_mono16k(media)
    dur = len(pcm) / SAMPLE_RATE
    print(f"[{time.strftime('%H:%M:%S')}] 时长 {fmt(dur)}（{dur:.0f}s），开始切块 ...", flush=True)

    if dur > MAX_SEC:
        print(f"⚠️ 音频 {fmt(dur)} 超过接口上限 {fmt(MAX_SEC)}，只处理前 {fmt(MAX_SEC)}", flush=True)
        pcm = pcm[: MAX_SEC * SAMPLE_RATE]
        dur = len(pcm) / SAMPLE_RATE

    chunks = plan_chunks(pcm)
    print(f"[{time.strftime('%H:%M:%S')}] 共 {len(chunks)} 块，开始上传转写 ...", flush=True)

    lines = []
    real_ts = 0
    for idx, (s, e) in enumerate(chunks, 1):
        seg_start, seg_end = s / SAMPLE_RATE, e / SAMPLE_RATE
        mp3 = encode_mp3(pcm[s:e])
        t1 = time.time()

        segs = None
        if cfg.get("verbose"):
            try:
                segs = call_api_verbose(cfg, key, mp3, f"chunk{idx}.mp3")
            except Exception as exc:          # 分段模式失败就退回整段估算，不中断任务
                print(f"  ⚠️ {idx}/{len(chunks)} 分段模式失败（{exc}），本块改用整段估算",
                      flush=True)
                segs = None

        if segs is not None:
            if not segs:
                print(f"  ⚠️ {idx}/{len(chunks)} [{fmt(seg_start)} -> {fmt(seg_end)}] 空文本",
                      flush=True)
                continue
            for a, b, t in segs:
                lines.append(f"[{fmt(seg_start + a)} -> {fmt(seg_start + b)}] {t}")
            real_ts += len(segs)
            chars = sum(len(t) for _, _, t in segs)
            print(f"  ✅ {idx}/{len(chunks)} [{fmt(seg_start)} -> {fmt(seg_end)}] "
                  f"{chars}字/{len(segs)}段 真时间戳 {time.time()-t1:.1f}s", flush=True)
            continue

        raw = call_api(cfg, key, mp3, f"chunk{idx}.mp3")
        text = clean_text(raw)
        if text:
            sub = emit_sentences(text, seg_start, seg_end)
            lines.extend(sub)
            print(f"  ✅ {idx}/{len(chunks)} [{fmt(seg_start)} -> {fmt(seg_end)}] "
                  f"{len(text)}字/{len(sub)}句 估算时间戳 {time.time()-t1:.1f}s", flush=True)
        else:
            print(f"  ⚠️ {idx}/{len(chunks)} [{fmt(seg_start)} -> {fmt(seg_end)}] 空文本", flush=True)

    if not lines:
        raise SystemExit("所有块都返回空文本，放弃")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    elapsed = time.time() - t0
    if real_ts and real_ts == len(lines):
        kind = "真时间戳"
    elif real_ts:
        kind = f"混合（{real_ts}/{len(lines)} 段真时间戳）"
    else:
        kind = "估算时间戳"
    print(f"[{time.strftime('%H:%M:%S')}] 完成，用时 {elapsed/60:.1f} 分钟，"
          f"共 {len(lines)} 段（{kind}） -> {out_path}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(f"❌ {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
