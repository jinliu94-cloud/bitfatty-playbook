#!/usr/bin/env python3
"""
01_vm_transcribe.py - 云端 CPU (faster-whisper + int8 + VAD) 批量下载并转写 YouTube 直播回放

特性：
- 仅下载低码率音频 + .info.json，转写完自动删除音频省空间
- 使用 faster-whisper (int8 量化 + Silero VAD 跳过静音段) 加速 CPU 转写
- 内置加密货币/交易领域简体中文提示词，关闭上下文累积防静音幻觉
- 支持断点续传、随机延迟防限流、--limit 限制期数
- 输出 YYYYMMDD_<id>.zh.srt 与 .info.json，直接兼容 02_batch.py
"""

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = BASE_DIR / "01_raw_subs"
ARCHIVE_FILENAME = ".transcribed_archive.txt"

DEFAULT_INITIAL_PROMPT = (
    "以下是比特币、以太坊、加密货币、合约交易、现货、K线技术分析、"
    "支撑位、阻力位、趋势线、均线、止损、止盈、做多、做空、仓位管理、"
    "回调、突破、山寨币相关的简体中文直播内容。"
)


def normalize_channel_url(url: str, tab: str = "streams") -> str:
    url = url.strip().rstrip("/")
    channel_root_patterns = (
        r"^https?://(www\.)?youtube\.com/@[^/]+$",
        r"^https?://(www\.)?youtube\.com/channel/[^/]+$",
        r"^https?://(www\.)?youtube\.com/c/[^/]+$",
        r"^https?://(www\.)?youtube\.com/user/[^/]+$",
    )
    for pattern in channel_root_patterns:
        if re.match(pattern, url):
            return f"{url}/{tab}"
    return url


def load_archive(archive_path: Path) -> set[str]:
    if not archive_path.exists():
        return set()
    return {
        line.strip()
        for line in archive_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def append_archive(archive_path: Path, video_id: str) -> None:
    with archive_path.open("a", encoding="utf-8") as f:
        f.write(f"{video_id}\n")


def build_ytdlp_base(args: argparse.Namespace) -> list[str]:
    cmd = [
        "yt-dlp",
        "--no-warnings",
        "--js-runtimes",
        "node",
        "--remote-components",
        "ejs:github",
    ]
    if args.cookies:
        cmd.extend(["--cookies", args.cookies])
    if args.proxy:
        cmd.extend(["--proxy", args.proxy])
    return cmd


def list_channel_videos(channel_url: str, args: argparse.Namespace) -> list[dict]:
    cmd = build_ytdlp_base(args) + [
        "--flat-playlist",
        "--dump-json",
        channel_url,
    ]
    print(f"[INFO] 正在获取频道列表: {channel_url}", flush=True)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print("[ERROR] 获取频道列表失败：", file=sys.stderr)
        print(proc.stderr.strip(), file=sys.stderr)
        sys.exit(1)

    videos: list[dict] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if item.get("id"):
            videos.append(item)
    return videos


def has_existing_srt(out_dir: Path, video_id: str) -> bool:
    for p in out_dir.glob("*.srt"):
        if f"_{video_id}." in p.name or p.name.startswith(f"{video_id}."):
            return True
    return False


def format_srt_timestamp(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    millis = int(round(seconds * 1000))
    hours, rem = divmod(millis, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def download_audio_and_info(
    video_id: str,
    out_dir: Path,
    tmp_dir: Path,
    min_duration: int,
    args: argparse.Namespace,
) -> tuple[Optional[Path], Optional[Path], str]:
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    tmp_template = str(tmp_dir / "%(upload_date|00000000)s_%(id)s.%(ext)s")

    cmd = build_ytdlp_base(args) + [
        "-f",
        "worstaudio[ext=m4a]/worstaudio/bestaudio",
        "--write-info-json",
        "--match-filter",
        f"duration >= {min_duration}",
        "--no-playlist",
        "-o",
        tmp_template,
        video_url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    combined = (proc.stdout + "\n" + proc.stderr).strip()

    if proc.returncode != 0:
        err_line = (
            proc.stderr.strip().splitlines()[-1]
            if proc.stderr.strip()
            else "未知错误"
        )
        return None, None, f"下载失败: {err_line}"

    if "does not pass filter" in combined:
        return None, None, "SKIP_SHORT"

    info_candidates = list(tmp_dir.glob(f"*_{video_id}.info.json"))
    audio_candidates = [
        p
        for p in tmp_dir.glob(f"*_{video_id}.*")
        if not p.name.endswith(".info.json") and not p.name.endswith(".part")
    ]

    if not audio_candidates:
        return None, None, "下载完成但未找到音频文件"

    audio_path = audio_candidates[0]
    info_path: Optional[Path] = None
    if info_candidates:
        src_info = info_candidates[0]
        dst_info = out_dir / src_info.name
        shutil.move(str(src_info), str(dst_info))
        info_path = dst_info

    return audio_path, info_path, "OK"


def transcribe_to_srt(
    model,
    audio_path: Path,
    srt_path: Path,
    beam_size: int,
    initial_prompt: str,
) -> tuple[int, float]:
    segments, info = model.transcribe(
        str(audio_path),
        language="zh",
        beam_size=beam_size,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        initial_prompt=initial_prompt,
        condition_on_previous_text=False,
    )

    blocks: list[str] = []
    prev_text = ""
    repeat_streak = 0
    idx = 0
    last_reported_min = 0

    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue

        if text == prev_text:
            repeat_streak += 1
            if repeat_streak >= 2:
                continue
        else:
            prev_text = text
            repeat_streak = 0

        idx += 1
        start = format_srt_timestamp(seg.start)
        end = format_srt_timestamp(seg.end)
        blocks.append(f"{idx}\n{start} --> {end}\n{text}\n")

        cur_min = int(seg.end // 60)
        if cur_min >= last_reported_min + 10:
            last_reported_min = cur_min
            print(
                f"     ... 已转写至 {cur_min} 分钟 ({idx} 句)",
                flush=True,
            )

    srt_path.write_text("\n".join(blocks), encoding="utf-8")
    return idx, float(getattr(info, "duration", 0.0) or 0.0)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="云端 CPU (faster-whisper) 批量转写 YouTube 直播回放为中文 SRT"
    )
    parser.add_argument(
        "channel_url",
        nargs="?",
        default="https://www.youtube.com/@bitfatty/streams",
        help="频道或直播回放列表 URL（默认: https://www.youtube.com/@bitfatty/streams）",
    )
    parser.add_argument(
        "--tab",
        choices=["streams", "videos"],
        default="streams",
        help="输入频道首页时自动补全的标签页（默认: streams）",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"输出目录（默认: {DEFAULT_OUT_DIR}）",
    )
    parser.add_argument(
        "--model",
        type=str,
        default="small",
        help="faster-whisper 模型尺寸（默认: small，可选 tiny/base/small/medium）",
    )
    parser.add_argument(
        "--beam-size",
        type=int,
        default=1,
        help="解码 beam_size（默认: 1，CPU 速度最快）",
    )
    parser.add_argument(
        "--threads",
        type=int,
        default=os.cpu_count() or 4,
        help="CPU 线程数（默认: 全部核心）",
    )
    parser.add_argument(
        "--min-duration",
        type=int,
        default=180,
        help="跳过小于该时长（秒）的视频（默认: 180）",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=3.0,
        help="每期下载之间的最小随机延迟秒数（默认: 3.0）",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=8.0,
        help="每期下载之间的最大随机延迟秒数（默认: 8.0）",
    )
    parser.add_argument(
        "--skip",
        type=int,
        default=0,
        help="跳过列表前 N 期未处理视频",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="仅处理前 N 期（0 表示不限制）",
    )
    parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="保留音频文件（默认转完即删）",
    )
    parser.add_argument("--cookies", type=str, default="", help="可选 cookies.txt")
    parser.add_argument("--proxy", type=str, default="", help="可选代理地址")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    from faster_whisper import WhisperModel

    out_dir: Path = args.out_dir
    tmp_dir = out_dir / "_tmp_audio"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    archive_path = out_dir / ARCHIVE_FILENAME

    if args.min_delay > args.max_delay:
        args.min_delay, args.max_delay = args.max_delay, args.min_delay

    channel_url = normalize_channel_url(args.channel_url, tab=args.tab)
    done_ids = load_archive(archive_path)

    videos = list_channel_videos(channel_url, args)
    print(f"[INFO] 共获取到 {len(videos)} 条直播回放记录", flush=True)

    queue: list[dict] = []
    skipped_done = 0
    skipped_short = 0

    for item in videos:
        vid = item["id"]
        if vid in done_ids or has_existing_srt(out_dir, vid):
            skipped_done += 1
            continue
        duration = item.get("duration")
        if duration is not None and duration < args.min_duration:
            skipped_short += 1
            continue
        queue.append(item)

    print(
        f"[INFO] 已完成跳过: {skipped_done} 期 | "
        f"短视频(<{args.min_duration}s)跳过: {skipped_short} 期 | "
        f"剩余待转写: {len(queue)} 期",
        flush=True,
    )

    if args.skip > 0:
        queue = queue[args.skip :]
    if args.limit > 0:
        queue = queue[: args.limit]
        print(f"[INFO] 已启用 --limit {args.limit}，本次仅处理 {len(queue)} 期", flush=True)

    if not queue:
        print("[INFO] 没有需要转写的新视频，任务结束。", flush=True)
        return

    print(
        f"[INFO] 正在加载 faster-whisper 模型: {args.model} "
        f"(cpu/int8, threads={args.threads}, beam={args.beam_size})...",
        flush=True,
    )
    t_load = time.time()
    model = WhisperModel(
        args.model,
        device="cpu",
        compute_type="int8",
        cpu_threads=args.threads,
    )
    print(f"[INFO] 模型加载完成 (耗时 {time.time() - t_load:.1f}s)", flush=True)

    success = 0
    failed = 0

    for idx, item in enumerate(queue, start=1):
        vid = item["id"]
        title = item.get("title") or vid
        duration = float(item.get("duration") or 0)
        dur_str = (
            f"{int(duration // 60)}:{int(duration % 60):02d}" if duration else "未知"
        )

        print(f"\n[{idx}/{len(queue)}] {title} ({vid}, 时长 {dur_str})", flush=True)
        print("  -> [1/2] 正在下载音频与元数据...", flush=True)
        t0 = time.time()
        audio_path, info_path, status = download_audio_and_info(
            vid, out_dir, tmp_dir, args.min_duration, args
        )

        if status == "SKIP_SHORT":
            append_archive(archive_path, vid)
            print(f"  -> [SKIP] 时长小于 {args.min_duration} 秒，已跳过", flush=True)
            continue

        if not audio_path:
            failed += 1
            print(f"  -> [FAIL] {status}", flush=True)
            continue

        size_mb = audio_path.stat().st_size / (1024 * 1024)
        print(
            f"  -> 下载完成 ({size_mb:.1f} MB, 耗时 {time.time() - t0:.1f}s)",
            flush=True,
        )

        stem = info_path.name[: -len(".info.json")] if info_path else audio_path.stem
        srt_path = out_dir / f"{stem}.zh.srt"

        print("  -> [2/2] 正在转写中文字幕...", flush=True)
        t1 = time.time()
        try:
            seg_count, actual_dur = transcribe_to_srt(
                model, audio_path, srt_path, args.beam_size, DEFAULT_INITIAL_PROMPT
            )
            tr_sec = time.time() - t1
            ref_dur = actual_dur or duration
            speed = (ref_dur / tr_sec) if (ref_dur > 0 and tr_sec > 0) else 0
            speed_str = f", {speed:.2f}x 实时速度" if speed > 0 else ""
            print(
                f"  -> [OK] 已生成 {srt_path.name} ({seg_count} 句, "
                f"耗时 {tr_sec:.1f}s{speed_str})",
                flush=True,
            )
            append_archive(archive_path, vid)
            success += 1
        except Exception as exc:
            failed += 1
            print(f"  -> [FAIL] 转写出错: {exc}", flush=True)
        finally:
            if not args.keep_audio and audio_path.exists():
                audio_path.unlink()

        if idx < len(queue):
            delay = random.uniform(args.min_delay, args.max_delay)
            print(f"  -> 随机等待 {delay:.1f} 秒防限流...", flush=True)
            time.sleep(delay)

    try:
        if tmp_dir.exists() and not any(tmp_dir.iterdir()):
            tmp_dir.rmdir()
    except OSError:
        pass

    print(
        f"\n[DONE] 本次完成：成功 {success} 期，失败 {failed} 期。输出目录: {out_dir}",
        flush=True,
    )


if __name__ == "__main__":
    main()
