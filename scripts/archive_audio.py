#!/usr/bin/env python3
"""原片瘦身：把 output/<标题>/视频.mp4 转成单声道 AAC 的 音频.m4a 后删除原片。

为什么安全：
  server/index.html:1013 找播放源时按 ['视频.mp4','音频.m4a','视频.mov','音频.mp3']
  顺序探测，换成 音频.m4a 后播放器和笔记里的时间戳跳转都不用改。

安全措施：
  1. 默认 --dry-run，只算账不动文件
  2. 转码先写 .tmp，校验时长一致且音轨非空，才原子替换
  3. 只有 --apply 才删原片，且删之前再次确认 音频.m4a 可打开

用法:
  python3 scripts/archive_audio.py                 # dry-run 出表
  python3 scripts/archive_audio.py --apply         # 真跑
  python3 scripts/archive_audio.py --apply --only "跨过死亡的海洋"
  python3 scripts/archive_audio.py --apply --keep "PalantirFDE"   # 这些保留原片
"""
import os, sys, glob, time, argparse, shutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "output")
VIDEO_NAMES = ("视频.mp4", "视频.mov", "视频.webm")
AUDIO_NAME = "音频.m4a"
BITRATE = 48000      # 单声道 48kbps，口播足够
RATE = 44100


def probe(path):
    """返回 (时长秒, 是否有音轨, 体积MB)"""
    import av
    mb = os.path.getsize(path) / 1048576
    try:
        with av.open(path) as c:
            dur = float(c.duration) / 1e6 if c.duration else 0.0
            has = bool(c.streams.audio)
        return dur, has, mb
    except Exception:
        return 0.0, False, mb


def transcode(src, dst):
    """单声道 AAC 转码，返回输出时长"""
    import av
    with av.open(src) as c:
        a = c.streams.audio[0]
        src_dur = float(c.duration) / 1e6 if c.duration else 0.0
        res = av.AudioResampler(format="fltp", layout="mono", rate=RATE)
        with av.open(dst, "w", format="mp4") as oc:
            st = oc.add_stream("aac", rate=RATE)
            st.layout = "mono"
            st.bit_rate = BITRATE
            for frame in c.decode(a):
                for f in res.resample(frame):
                    oc.mux(st.encode(f))
            for f in res.resample(None):
                oc.mux(st.encode(f))
        return src_dur


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")
    ap.add_argument("--only", default="", help="只处理标题包含该串的目录")
    ap.add_argument("--keep", default="", help="标题包含该串则保留原片，逗号分隔")
    ap.add_argument("--min-mb", type=float, default=0, help="只处理原片大于该体积的")
    args = ap.parse_args()

    keeps = [k.strip() for k in args.keep.split(",") if k.strip()]
    dirs = sorted([d for d in glob.glob(os.path.join(OUT, "*")) if os.path.isdir(d)])
    rows, saved, errors = [], 0.0, []

    for d in dirs:
        title = os.path.basename(d)
        if args.only and args.only not in title:
            continue
        if any(k in title for k in keeps):
            continue
        src = next((os.path.join(d, n) for n in VIDEO_NAMES if os.path.exists(os.path.join(d, n))), None)
        if not src:
            continue
        dur, has, mb = probe(src)
        if mb < args.min_mb:
            continue
        if not has:
            errors.append((title, "无音轨，跳过"))
            continue
        # 估算：48kbps 单声道 ≈ 6 KB/s
        est = dur * BITRATE / 8 / 1024 / 1024
        dst = os.path.join(d, AUDIO_NAME)

        if args.apply:
            tmp = dst + ".tmp"
            t0 = time.time()
            try:
                src_dur = transcode(src, tmp)
                out_dur, out_has, out_mb = probe(tmp)
                if not out_has or out_dur < 1:
                    raise RuntimeError("输出无音轨")
                if src_dur and abs(out_dur - src_dur) > max(2.0, src_dur * 0.01):
                    raise RuntimeError(f"时长不符 {src_dur:.1f} vs {out_dur:.1f}")
                os.replace(tmp, dst)
                # 删原片前最后确认
                _, ok, _ = probe(dst)
                if not ok:
                    raise RuntimeError("替换后音频不可读，原片保留")
                os.remove(src)
                saved += mb - out_mb
                rows.append((title, mb, out_mb, dur, time.time() - t0, "done", AUDIO_NAME))
                print(f"✅ {title[:34]:34s} {mb:6.1f} → {out_mb:5.1f} MB  ({time.time()-t0:.0f}s)", flush=True)
            except Exception as e:
                if os.path.exists(tmp):
                    os.remove(tmp)
                errors.append((title, str(e)))
                print(f"❌ {title[:34]:34s} {e}", flush=True)
        else:
            rows.append((title, mb, est, dur, 0, "dry", "视频.mp4"))
            saved += mb - est

    print("\n" + "=" * 78)
    mode = "APPLY" if args.apply else "DRY-RUN（未改动任何文件）"
    print(f"{'标题':36s} {'原片MB':>7s} {'目标MB':>7s} {'时长':>7s}  {'状态':>5s}")
    for t, a, b, dur, _, st, _n in sorted(rows, key=lambda r: -r[1]):
        print(f"{t[:36]:36s} {a:7.1f} {b:7.1f} {int(dur//60):3d}:{int(dur%60):02d}  {st:>5s}")
    tot_a = sum(r[1] for r in rows)
    tot_b = sum(r[2] for r in rows)
    print("-" * 78)
    print(f"{'合计 ' + str(len(rows)) + ' 条':36s} {tot_a:7.1f} {tot_b:7.1f}"
          f"  节省 {tot_a-tot_b:.1f} MB  ({tot_a/tot_b if tot_b else 0:.1f}x)")
    if errors:
        print("\n跳过/失败:")
        for t, e in errors:
            print(f"  - {t[:40]}: {e}")
    if not args.apply:
        print("\n这是 dry-run。确认无误后加 --apply 执行。")


if __name__ == "__main__":
    main()
