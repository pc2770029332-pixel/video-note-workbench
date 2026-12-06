#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sherpa-onnx + Paraformer 中文转写：本地文件 -> 带时间戳的中文文字稿。

用法（与 transcribe_any.py 参数完全一致，方便直接换引擎）:
    python3 transcribe_sherpa.py <音视频文件> <输出txt> [模型名] [线程数]

模型名映射:
    paraformer-zh-small  -> sherpa-onnx-paraformer-zh-small（默认，74MB int8，快）
    paraformer-zh        -> sherpa-onnx-paraformer-zh（223MB，慢但更准）

环境变量:
    SHERPA_MODEL_DIR   模型目录（默认 项目根/.models）
    SHERPA_VAD          silero_vad.onnx 路径（默认 项目根/.models/silero_vad.onnx）
    SHERPA_CHUNK_SEC    单段解码上限秒数（默认 25，Paraformer 非流式，过长会退化）
    SHERPA_THREADS      ONNX 线程数（默认 min(4, cpu)）
    SHERPA_PUNCT        标点模型目录；设为 off 关闭标点还原
    SHERPA_TERMS        术语表（空格分隔），用于还原英文专名大小写
    SHERPA_HOTWORDS     hotwords 文件路径（可选，Paraformer 的 Aho-Corasick 偏置）
    SHERPA_HOTWORDS_SCORE  hotwords 权重（默认 2.0）
    SHERPA_MIN_SPEECH   人声占比下限（默认 0.35），低于此值判为背景音乐
    SHERPA_MIN_DENSITY  字密度下限（默认 4.0 字/人声秒），低于此值判为空转写

依赖: sherpa-onnx + av + numpy，纯 CPU，无需 torch / ffmpeg
"""
import os
import re
import sys
import time
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_DIR = os.environ.get("SHERPA_MODEL_DIR") or os.path.join(ROOT, ".models")
VAD_PATH = os.environ.get("SHERPA_VAD") or os.path.join(MODEL_DIR, "silero_vad.onnx")
CHUNK_SEC = float(os.environ.get("SHERPA_CHUNK_SEC", "25"))
PUNCT_DIR = os.environ.get("SHERPA_PUNCT") or os.path.join(
    MODEL_DIR, "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8")
MIN_SPEECH = float(os.environ.get("SHERPA_MIN_SPEECH", "0.35"))
MIN_DENSITY = float(os.environ.get("SHERPA_MIN_DENSITY", "4.0"))
MIN_TOTAL_DENSITY = float(os.environ.get("SHERPA_MIN_TOTAL_DENSITY", "2.6"))
HOTWORDS_FILE = os.environ.get("SHERPA_HOTWORDS") or ""
HOTWORDS_SCORE = float(os.environ.get("SHERPA_HOTWORDS_SCORE", "2.0"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from postfix import TERMS, FIX, merge_split_letters, fix_terms, fix_aliases  # noqa: E402

SR = 16000

MODELS = {
    "paraformer-zh-small": "sherpa-onnx-paraformer-zh-small-2024-03-09",
    "paraformer-zh": "sherpa-onnx-paraformer-zh-2023-09-14",
}

if len(sys.argv) < 3:
    print(__doc__)
    sys.exit(1)

audio = sys.argv[1]
out_path = sys.argv[2]
model_name = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] in MODELS else "paraformer-zh-small"
threads = int(sys.argv[4]) if len(sys.argv) > 4 else min(4, os.cpu_count() or 4)

import sherpa_onnx


def fmt(sec):
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def load_audio_16k(path):
    """任意音视频 -> 16k 单声道 float32。优先 PyAV，退化到 wave。"""
    try:
        import av
        with av.open(path) as c:
            if not c.streams.audio:
                print("❌ 这个文件没有音轨（只有画面），转写不了：%s" % os.path.basename(path), flush=True)
                sys.exit(2)
            rs = av.AudioResampler(format="flt", layout="mono", rate=SR)
            buf = []
            for frame in c.decode(audio=0):
                for rf in rs.resample(frame):
                    buf.append(rf.to_ndarray().reshape(-1))
            for rf in rs.resample(None):
                buf.append(rf.to_ndarray().reshape(-1))
            return np.concatenate(buf).astype(np.float32) if buf else np.zeros(0, np.float32)
    except ImportError:
        pass
    with wave.open(path) as f:
        sr = f.getframerate()
        s = np.frombuffer(f.readframes(f.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    if sr != SR:
        idx = (np.arange(int(len(s) / sr * SR)) * sr / SR).astype(np.int64)
        s = s[np.clip(idx, 0, len(s) - 1)]
    return s


def vad_segments(samples):
    """silero VAD 切出人声区间，返回 [(start_sample, end_sample), ...]。"""
    if not os.path.exists(VAD_PATH):
        return [(0, len(samples))]
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = VAD_PATH
    cfg.silero_vad.threshold = 0.5
    cfg.silero_vad.min_silence_duration = 0.35
    cfg.silero_vad.min_speech_duration = 0.25
    cfg.silero_vad.max_speech_duration = float(CHUNK_SEC)
    cfg.silero_vad.window_size = 512
    cfg.sample_rate = SR
    cfg.num_threads = int(os.environ.get("SHERPA_VAD_THREADS", "2"))
    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=180)
    win = cfg.silero_vad.window_size
    segs = []
    i = 0
    while i + win <= len(samples):
        vad.accept_waveform(samples[i:i + win])
        while not vad.empty():
            seg = vad.front
            start = seg.start
            segs.append((start, start + len(seg.samples)))
            vad.pop()
        i += win
    vad.flush()
    while not vad.empty():
        seg = vad.front
        start = seg.start
        segs.append((start, start + len(seg.samples)))
        vad.pop()
    vad.reset()
    return segs or [(0, len(samples))]


def split_long(segs, max_len):
    """把超过 max_len 的段按时间均分，避免 Paraformer 长输入退化。"""
    out = []
    for a, b in segs:
        while b - a > max_len:
            out.append((a, a + max_len))
            a += max_len
        if b > a:
            out.append((a, b))
    return out


def make_punct():
    """标点还原器；模型缺失或 SHERPA_PUNCT=off 时返回 None（退化为原样输出）。"""
    if PUNCT_DIR.lower() in ("off", "0", "false", "no"):
        return None
    onnx = os.path.join(PUNCT_DIR, "model.int8.onnx")
    if not os.path.exists(onnx):
        onnx = os.path.join(PUNCT_DIR, "model.onnx")
    if not os.path.exists(onnx):
        return None
    cfg = sherpa_onnx.OfflinePunctuationConfig(
        model=sherpa_onnx.OfflinePunctuationModelConfig(ct_transformer=onnx, num_threads=2))
    return sherpa_onnx.OfflinePunctuation(cfg)


def merge_split_letters(text):
    """Paraformer 会把缩写拆成单字母：s k u -> sku。

    不能用 \\b：中文在 Python 正则里算 word char，\\bs\\b 在 "设置s k u价格" 里根本不匹配。
    用 ASCII 前后视断言才正确。
    """
    return re.sub(r"(?<![A-Za-z])(?:[A-Za-z] ){1,5}[A-Za-z](?![A-Za-z])",
                  lambda m: m.group(0).replace(" ", ""), text)


def fix_terms(text):
    """英文专名还原标准大写；长词优先，避免 AI 抢走 AIAgent 的前两个字母。"""
    for t in sorted(TERMS, key=len, reverse=True):
        text = re.sub(rf"(?<![A-Za-z]){re.escape(t)}(?![A-Za-z])", t, text, flags=re.I)
    return text


def fix_aliases(text):
    """同音/连写纠错：拍票->PayPal、shop five payments->Shopify Payments 等。"""
    for pat, repl in FIX:
        try:
            text = re.sub(pat, repl, text)
        except re.error:
            continue
    return text


def polish(text, punct):
    text = merge_split_letters(text)
    text = fix_aliases(text)
    text = fix_terms(text)
    if punct is not None:
        text = punct.add_punctuation(text)
    return text.strip()


def speech_stats(samples, segs):
    """返回 (人声占比, 字密度)，用于空转写判定。"""
    speech_sec = sum(b - a for a, b in segs) / SR
    return speech_sec / max(len(samples) / SR, 0.1), speech_sec


t0 = time.time()
model_dir = os.path.join(MODEL_DIR, MODELS[model_name])
onnx_path = os.path.join(model_dir, "model.int8.onnx")
if not os.path.exists(onnx_path):
    onnx_path = os.path.join(model_dir, "model.onnx")
tokens_path = os.path.join(model_dir, "tokens.txt")
if not os.path.exists(tokens_path):
    print(f"❌ 模型没找到：{model_dir}\n   先跑 scripts/fetch_sherpa_model.sh", flush=True)
    sys.exit(2)

print(f"[{time.strftime('%H:%M:%S')}] 载入音频 {os.path.basename(audio)} ...", flush=True)
samples = load_audio_16k(audio)
dur = len(samples) / SR
print(f"[{time.strftime('%H:%M:%S')}] 时长 {dur/60:.1f} 分钟，VAD 切分中 ...", flush=True)
segs = split_long(vad_segments(samples), int(CHUNK_SEC * SR))
print(f"[{time.strftime('%H:%M:%S')}] 人声段 {len(segs)} 个，载入模型 {model_name} (threads={threads}) ...", flush=True)

rec = sherpa_onnx.OfflineRecognizer.from_paraformer(
    paraformer=onnx_path,
    tokens=tokens_path,
    num_threads=threads,
    sample_rate=SR,
    feature_dim=80,
    decoding_method="greedy_search",
)

def decode_seg(a, b, depth=0):
    """解码单个区间。返回 (text, ok, err)。

    onnxruntime 偶发 Reshape 崩溃（"Non-zero status code ... Input shape:{0,320}"）：
    一旦抛出，这段内容会整段消失且不留痕迹。这里二分重试，最多两跳，
    实在解不出来才放弃，并由调用方登记——丢了多少、丢了哪几秒，最后写进 信息.txt。
    """
    try:
        st = rec.create_stream()
        st.accept_waveform(SR, samples[a:b])
        rec.decode_stream(st)
        return (st.result.text or "").strip(), True, ""
    except Exception as exc:
        err = f"{type(exc).__name__}: {str(exc)[:60]}"
        if depth < 2 and (b - a) > int(0.8 * SR):
            mid = (a + b) // 2
            t1, ok1, e1 = decode_seg(a, mid, depth + 1)
            t2, ok2, e2 = decode_seg(mid, b, depth + 1)
            if ok1 and ok2:
                return (t1 + t2).strip(), True, ""
            return (t1 + t2).strip(), False, (e1 or e2 or err)
        return "", False, err


punct = make_punct()
print(f"[{time.strftime('%H:%M:%S')}] 开始转写 ...（标点={'on' if punct else 'off'}）", flush=True)
lines = []
lost = []
for a, b in segs:
    text, ok, err = decode_seg(a, b)
    if not ok:
        lost.append((a, b, err))          # 一条 seg 只登记一次，不重复计数
    if not text:
        continue
    if not text:
        continue
    text = polish(text, punct)
    if not text:
        continue
    line = f"[{fmt(a/SR)} -> {fmt(b/SR)}] {text}"
    lines.append(line)
    print(line, flush=True)

# ---- 空转写判定：人声占比 + 字密度双指标（纯音乐不能伪装成成功）
total_sec = max(len(samples) / SR, 0.1)
speech_sec = sum(b - a for a, b in segs) / SR
ratio = speech_sec / total_sec
body = "".join(re.sub(r"^\[[0-9:]+ -> [0-9:]+\]\s*", "", l) for l in lines)
body = re.sub(r"\s", "", body)
density = len(body) / max(speech_sec, 0.1)
total_density = len(body) / total_sec

print(f"[{time.strftime('%H:%M:%S')}] 人声占比 {ratio*100:.1f}% / 人声 {speech_sec:.1f}s / "
      f"{len(body)} 字 / 字密度 {density:.2f} / 全片密度 {total_density:.2f}", flush=True)

# 崩溃丢段：内容丢了必须留痕，否则「完成」是假的
if lost:
    lost_sec = sum(b - a for a, b, _ in lost) / SR
    print(f"⚠️ 有 {len(lost)} 段解码失败，共约 {lost_sec:.1f} 秒内容缺失（已记录到 信息.txt）", flush=True)
    for a, b, err in lost[:10]:
        print(f"   · [{fmt(a/SR)} -> {fmt(b/SR)}] {err}", flush=True)

if not lines or len(body) < 5:
    print(f"⚠️ 空转写：{len(lines)} 段 / {len(body)} 字 —— 疑似纯音乐或无人声", flush=True)
    sys.exit(2)
if ratio < MIN_SPEECH:
    print(f"⚠️ 空转写：人声占比仅 {ratio*100:.1f}%（下限 {MIN_SPEECH*100:.0f}%）—— 以背景音乐为主", flush=True)
    sys.exit(2)
if density < MIN_DENSITY:
    print(f"⚠️ 空转写：字密度仅 {density:.2f} 字/人声秒（下限 {MIN_DENSITY}）—— 人声里没有可读内容", flush=True)
    sys.exit(2)
if total_density < MIN_TOTAL_DENSITY:
    print(f"⚠️ 空转写：全片密度仅 {total_density:.2f} 字/秒（下限 {MIN_TOTAL_DENSITY}）"
          f"—— 几分钟的视频只有零星几句，实质是背景音", flush=True)
    sys.exit(2)

with open(out_path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines))

# 把丢段记录追加到同目录的 信息.txt（没这个文件就跳过，不动其它字段）
if lost:
    info_path = os.path.join(os.path.dirname(os.path.abspath(out_path)), "信息.txt")
    try:
        old = open(info_path, encoding="utf-8").read() if os.path.exists(info_path) else ""
        old = "\n".join(l for l in old.splitlines() if not l.startswith("丢段:"))
        spans = ", ".join(f"{fmt(a/SR)}-{fmt(b/SR)}" for a, b, _ in lost[:20])
        with open(info_path, "w", encoding="utf-8") as f:
            f.write((old + "\n" if old else "") +
                    f"丢段: {len(lost)} 段 / 约 {sum(b-a for a,b,_ in lost)/SR:.1f} 秒 / {spans}\n")
    except Exception:
        pass

elapsed = time.time() - t0
print(f"[{time.strftime('%H:%M:%S')}] 完成，用时 {elapsed:.1f} 秒，共 {len(lines)} 段 -> {out_path}", flush=True)
