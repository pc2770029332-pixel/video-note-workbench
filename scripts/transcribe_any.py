#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用音视频转写：本地文件 -> 带时间戳的中文文字稿。

用法:
    python3 transcribe_any.py <音视频文件> <输出txt> [模型] [线程数]

环境变量:
    WHISPER_MODEL_DIR  模型缓存目录（默认 ~/.cache/huggingface/hub）
    WHISPER_PROMPT     领域提示词，可显著提升专有名词准确率

依赖: faster-whisper（本机 /usr/local/bin/python3 已装 1.1.0，可直接读 mp4，无需 ffmpeg）
"""
import sys
import os
import time

from faster_whisper import WhisperModel

if len(sys.argv) < 3:
    print(__doc__)
    sys.exit(1)

audio = sys.argv[1]
out_path = sys.argv[2]
model_size = sys.argv[3] if len(sys.argv) > 3 else os.environ.get("WHISPER_MODEL", "small")
threads = int(sys.argv[4]) if len(sys.argv) > 4 else min(4, os.cpu_count() or 4)

MODEL_DIR = os.environ.get("WHISPER_MODEL_DIR", os.path.expanduser("~/.cache/huggingface/hub"))
os.makedirs(MODEL_DIR, exist_ok=True)

# 领域提示词：把视频里高频出现的术语先喂给模型，能明显减少同音错字。
# 前半句固定写死：不加这句时 whisper 经常整篇吐繁体。
PROMPT = os.environ.get("WHISPER_PROMPT") or "以下内容是普通话，请用简体中文记录。"

# ---- 性能与词表开关：全部走环境变量，回滚只改 .env，不动代码 ----
# beam_size 5 -> 1：省掉 5 路候选搜索，中文口播上内容几乎不变，速度快数倍
BEAM = int(os.environ.get("WHISPER_BEAM", "1"))
# 批量解码（faster-whisper 1.1 自带的 BatchedInferencePipeline），默认关，实测后再开
BATCH = os.environ.get("WHISPER_BATCH", "off").lower() in ("on", "1", "true", "yes")
BATCH_SIZE = int(os.environ.get("WHISPER_BATCH_SIZE", "8"))

# 领域词表：品牌名/英文术语/高频中文概念。whisper-small 对英文专名容易音译，
# 喂给它做解码偏置（不是塞进上文，不会被当成正文续写）。
DEFAULT_HOTWORDS = (
    "Codex Obsidian DeepSeek Agent RPA 跨境电商 亚马逊 独立站"
)
HOTWORDS = (os.environ.get("WHISPER_HOTWORDS") or DEFAULT_HOTWORDS).strip()


# whisper 有时仍会吐繁体，兜一层转换
try:
    import opencc
    _t2s = opencc.OpenCC("t2s").convert
except Exception:
    _t2s = lambda x: x


def to_simplified(text):
    return _t2s(text) if _t2s else text


# 与 sherpa 共用同一套后处理（术语大小写 + 同音纠错 + 中文词表）。
# 之前 whisper 侧一条规则都没有，一换引擎品牌词就退回「系统性错字 20 处/条」。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from postfix import polish_text
except Exception:            # postfix 缺失时不能挡住转写本身
    polish_text = lambda x: x


def fmt(sec):
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


# 先确认有音轨，否则给一句人话而不是堆栈
try:
    import av as _av
    with _av.open(audio) as _c:
        if not _c.streams.audio:
            print("❌ 这个文件没有音轨（只有画面），转写不了：%s" % os.path.basename(audio), flush=True)
            sys.exit(2)
except ImportError:
    pass

t0 = time.time()
print(f"[{time.strftime('%H:%M:%S')}] 载入模型 {model_size} (threads={threads}) ...", flush=True)
model = WhisperModel(
    model_size,
    device="cpu",
    compute_type="int8",
    download_root=MODEL_DIR,
    cpu_threads=threads,
)

print(f"[{time.strftime('%H:%M:%S')}] 开始转写 {os.path.basename(audio)} ...", flush=True)
_kw = dict(
    language="zh",
    beam_size=BEAM,
    vad_filter=True,
    vad_parameters=dict(min_silence_duration_ms=500),
    initial_prompt=PROMPT,
)
if HOTWORDS:
    _kw["hotwords"] = HOTWORDS

if BATCH:
    from faster_whisper import BatchedInferencePipeline
    engine = BatchedInferencePipeline(model)
    _kw["batch_size"] = BATCH_SIZE
    # 批量解码默认 without_timestamps=True（只给整块时间），
    # 关掉才能保住逐句时间戳，笔记里的时间点才能点
    _kw["without_timestamps"] = False
    print(f"[{time.strftime('%H:%M:%S')}] 批量解码 batch_size={BATCH_SIZE} beam={BEAM} "
          f"hotwords={len(HOTWORDS.split())}词", flush=True)
else:
    engine = model
    print(f"[{time.strftime('%H:%M:%S')}] 单路解码 beam={BEAM} "
          f"hotwords={len(HOTWORDS.split()) if HOTWORDS else 0}词", flush=True)

segments, info = engine.transcribe(audio, **_kw)

lines = []
for seg in segments:
    line = f"[{fmt(seg.start)} -> {fmt(seg.end)}] {polish_text(to_simplified(seg.text.strip()))}"
    lines.append(line)
    print(line, flush=True)

with open(out_path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines))

elapsed = time.time() - t0
print(f"[{time.strftime('%H:%M:%S')}] 完成，用时 {elapsed/60:.1f} 分钟，共 {len(lines)} 段 -> {out_path}", flush=True)
