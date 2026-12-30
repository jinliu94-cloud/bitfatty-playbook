#!/usr/bin/env python3
"""
01_local_mac_transcribe.py - Mac Apple Silicon (M1/M2/M3/M4) 专用的 YouTube 直播回放本地转写脚本

工作流：
1. 调用 yt-dlp 获取频道直播回放列表（默认 /streams），跳过小于 3 分钟的视频
2. 逐期下载 .info.json + 最低码率音频（体积小、下载快）
3. 使用 mlx-whisper（Apple Silicon GPU 加速）本地转写为简体中文 .zh.srt
4. 转写完成后自动删除临时音频文件，节省磁盘空间
5. 支持断点续传、随机延迟防限流、--limit 小批量测试、--cookies-from-browser / --proxy

输出文件（全部保存在 01_raw_subs/）：
- YYYYMMDD_<video_id>.info.json
- YYYYMMDD_<video_id>.zh.srt
与 02_batch.py 完全兼容，转完后直接打包 01_raw_subs/ 上传即可进入清洗和蒸馏流程。
"""

import argparse
import json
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

DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"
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


def check_dependencies() -> None:
    missing = []
    if not shutil.which("yt-dlp"):
        missing.append("yt-dlp (安装: pip install -U yt-dlp 或 brew install yt-dlp)")
    if not shutil.which("ffmpeg"):
        missing.append("ffmpeg (安装: brew install ffmpeg)")
    try:
        import mlx_whisper  # noqa: F401
    except ImportError:
        missing.append("mlx-whisper (安装: pip install -U mlx-whisper)")

    if missing:
        print("[ERROR] 缺少以下依赖，请先安装：", file=sys.stderr)
        for item in missing:
            print(f"  - {item}", file=sys.stderr)
        sys.exit(1)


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
    cmd = ["yt-dlp", "--no-warnings"]
    # 如果没有 deno 但安装了 node，自动启用 node 解决 YouTube JS 挑战
    if not shutil.which("deno") and shutil.which("node"):
        cmd.extend(["--js-runtimes", "node", "--remote-components", "ejs:github"])
    if args.cookies:
        cmd.extend(["--cookies", args.cookies])
    if args.cookies_from_browser:
        cmd.extend(["--cookies-from-browser", args.cookies_from_browser])
    if args.proxy:
        cmd.extend(["--proxy", args.proxy])
    return cmd


def list_channel_videos(channel_url: str, args: argparse.Namespace) -> list[dict]:
    cmd = build_ytdlp_base(args) + [
        "--flat-playlist",
        "--dump-json",
        channel_url,
    ]
    print(f"[INFO] 正在获取频道列表: {channel_url}")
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


def write_srt(segments: list[dict], srt_path: Path) -> int:
    """将 mlx-whisper 输出的 segments 写入标准 SRT，顺便过滤连续重复幻觉句。"""
    blocks: list[str] = []
    prev_text = ""
    repeat_streak = 0
    idx = 0

    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue

        # 防止长静音段出现连续重复幻觉
        if text == prev_text:
            repeat_streak += 1
            if repeat_streak >= 2:
                continue
        else:
            prev_text = text
            repeat_streak = 0

        idx += 1
        start = format_srt_timestamp(seg.get("start", 0.0))
        end = format_srt_timestamp(seg.get("end", 0.0))
        blocks.append(f"{idx}\n{start} --> {end}\n{text}\n")

    srt_path.write_text("\n".join(blocks), encoding="utf-8")
    return idx


def download_audio_and_info(
    video_id: str,
    out_dir: Path,
    tmp_dir: Path,
    min_duration: int,
    args: argparse.Namespace,
) -> tuple[Optional[Path], Optional[Path], str]:
    """
    下载单个视频的 .info.json 和低码率音频。
    返回 (audio_path, info_json_path, status_msg)
    """
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    # 先把音频和 info.json 都下到 tmp_dir，成功后把 info.json 移到 out_dir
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
        err_line = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "未知错误"
        return None, None, f"下载失败: {err_line}"

    if "does not pass filter" in combined:
        return None, None, f"SKIP_SHORT"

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


def transcribe_audio(
    audio_path: Path,
    srt_path: Path,
    model_repo: str,
    initial_prompt: str,
) -> int:
    import mlx_whisper

    result = mlx_whisper.transcribe(
        str(audio_path),
        path_or_hf_repo=model_repo,
        language="zh",
        initial_prompt=initial_prompt,
        condition_on_previous_text=False,
        verbose=False,
    )
    segments = result.get("segments") or []
    return write_srt(segments, srt_path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Mac Apple Silicon 本地批量转写 YouTube 直播回放为中文 SRT（mlx-whisper）"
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
        default=DEFAULT_MODEL,
        help=(
            f"mlx-whisper 模型（默认: {DEFAULT_MODEL}；"
            "8GB 内存可改用 mlx-community/whisper-medium-mlx）"
        ),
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
        help="跳过列表前 N 期未处理视频（方便分段抓取）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="仅处理前 N 期（0 表示不限制，测试建议先设为 3 或 5）",
    )
    parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="转写完成后保留音频文件（默认自动删除以节省空间）",
    )
    parser.add_argument(
        "--cookies",
        type=str,
        default="",
        help="可选：Netscape 格式 cookies.txt 路径",
    )
    parser.add_argument(
        "--cookies-from-browser",
        type=str,
        default="",
        help="可选：从浏览器读取 cookie（如 chrome / safari / firefox）",
    )
    parser.add_argument(
        "--proxy",
        type=str,
        default="",
        help="可选：代理地址，例如 http://127.0.0.1:7890",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    check_dependencies()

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
    print(f"[INFO] 共获取到 {len(videos)} 条直播回放记录")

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
        f"剩余待转写: {len(queue)} 期"
    )

    if args.skip > 0:
        queue = queue[args.skip :]
        print(f"[INFO] 已跳过前 {args.skip} 期，剩余 {len(queue)} 期")

    if args.limit > 0:
        queue = queue[: args.limit]
        print(f"[INFO] 已启用 --limit {args.limit}，本次仅处理 {len(queue)} 期")

    if not queue:
        print("[INFO] 没有需要转写的新视频，任务结束。")
        return

    print(f"[INFO] 使用模型: {args.model}（首次运行会自动从 HuggingFace 下载模型权重）")

    success = 0
    failed = 0

    for idx, item in enumerate(queue, start=1):
        vid = item["id"]
        title = item.get("title") or vid
        duration = float(item.get("duration") or 0)
        dur_str = f"{int(duration // 60)}:{int(duration % 60):02d}" if duration else "未知"

        print(f"\n[{idx}/{len(queue)}] {title} ({vid}, 时长 {dur_str})")
        print("  -> [1/2] 正在下载音频与元数据...")
        t0 = time.time()
        audio_path, info_path, status = download_audio_and_info(
            vid, out_dir, tmp_dir, args.min_duration, args
        )

        if status == "SKIP_SHORT":
            append_archive(archive_path, vid)
            print(f"  -> [SKIP] 时长小于 {args.min_duration} 秒，已跳过")
            continue

        if not audio_path:
            failed += 1
            print(f"  -> [FAIL] {status}")
            continue

        dl_sec = time.time() - t0
        size_mb = audio_path.stat().st_size / (1024 * 1024)
        print(f"  -> 下载完成 ({size_mb:.1f} MB, 耗时 {dl_sec:.1f}s)")

        # 与 .info.json 保持一致的文件名前缀：YYYYMMDD_<id>.zh.srt
        stem = info_path.name[: -len(".info.json")] if info_path else audio_path.stem
        srt_path = out_dir / f"{stem}.zh.srt"

        print("  -> [2/2] 正在调用 mlx-whisper 本地转写...")
        t1 = time.time()
        try:
            seg_count = transcribe_audio(
                audio_path, srt_path, args.model, DEFAULT_INITIAL_PROMPT
            )
            tr_sec = time.time() - t1
            speed = (duration / tr_sec) if (duration > 0 and tr_sec > 0) else 0
            speed_str = f", {speed:.1f}x 实时速度" if speed > 0 else ""
            print(
                f"  -> [OK] 已生成 {srt_path.name} ({seg_count} 条字幕, "
                f"转写耗时 {tr_sec:.1f}s{speed_str})"
            )
            append_archive(archive_path, vid)
            success += 1
        except Exception as exc:
            failed += 1
            print(f"  -> [FAIL] 转写出错: {exc}")
        finally:
            if not args.keep_audio and audio_path.exists():
                audio_path.unlink()

        if idx < len(queue):
            delay = random.uniform(args.min_delay, args.max_delay)
            print(f"  -> 随机等待 {delay:.1f} 秒防限流...")
            time.sleep(delay)

    # 清理空的临时目录
    try:
        if tmp_dir.exists() and not any(tmp_dir.iterdir()):
            tmp_dir.rmdir()
    except OSError:
        pass

    print(
        f"\n[DONE] 本次运行完成：成功 {success} 期，失败 {failed} 期。\n"
        f"       输出目录: {out_dir}\n"
        f"       完成后可执行打包命令上传：\n"
        f"       zip -r bitfatty_subs.zip 01_raw_subs/ -x '01_raw_subs/_tmp_audio/*'"
    )


if __name__ == "__main__":
    main()
