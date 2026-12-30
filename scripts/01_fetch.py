#!/usr/bin/env python3
"""
01_fetch.py - 批量下载 YouTube 频道字幕（优先中文，其次英文）和 .info.json

功能特性：
- 自动跳过小于指定时长（默认 180 秒 / 3 分钟）的视频
- 优先下载中文字幕（手动 + 自动生成），无中文时自动回退到英文字幕
- 每次请求之间加入随机延迟，防止触发 YouTube 限流
- 支持断点续传（记录已处理视频 ID 到 archive 文件，中断后可直接重跑）
- 支持 --limit 参数用于小批量测试（例如先测前 5 期）
"""

import argparse
import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = BASE_DIR / "01_raw_subs"
ARCHIVE_FILENAME = ".fetched_archive.txt"

ZH_SUB_LANGS = "zh-Hans,zh-CN,zh,zh-orig,zh-Hant,zh-TW,zh-HK,zh-SG"
EN_SUB_LANGS = "en,en-orig,en-US,en-GB"


def normalize_channel_url(url: str, tab: str = "videos") -> str:
    """如果传入的是频道首页 URL，自动补全指定标签页（如 /videos 或 /streams）。"""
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


def build_common_args(args: argparse.Namespace) -> list[str]:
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
    if args.cookies_from_browser:
        cmd.extend(["--cookies-from-browser", args.cookies_from_browser])
    if args.proxy:
        cmd.extend(["--proxy", args.proxy])
    return cmd


def list_channel_videos(channel_url: str, args: argparse.Namespace) -> list[dict]:
    """使用 --flat-playlist 快速拉取频道视频列表。"""
    cmd = build_common_args(args) + [
        "--flat-playlist",
        "--dump-json",
        channel_url,
    ]
    print(f"[INFO] 正在获取频道视频列表: {channel_url}")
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
        vid = item.get("id")
        if not vid:
            continue
        videos.append(item)
    return videos


def find_subtitle_files(out_dir: Path, video_id: str) -> list[Path]:
    """查找该 video_id 已下载的字幕文件。"""
    subs: list[Path] = []
    for ext in ("*.vtt", "*.srt"):
        for p in out_dir.glob(ext):
            if f"_{video_id}." in p.name or p.name.startswith(f"{video_id}."):
                subs.append(p)
    return subs


def find_info_json(out_dir: Path, video_id: str) -> Optional[Path]:
    for p in out_dir.glob("*.info.json"):
        if p.name.endswith(f"_{video_id}.info.json") or p.name == f"{video_id}.info.json":
            return p
    return None


def has_english_subs_in_info(info_path: Optional[Path]) -> bool:
    """检查 .info.json 中是否存在英文字幕（手动或自动），避免无效请求。"""
    if not info_path or not info_path.exists():
        return True  # 无 info.json 时保守尝试一次
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True

    en_keys = {"en", "en-orig", "en-US", "en-GB"}
    for field in ("subtitles", "automatic_captions"):
        tracks = data.get(field) or {}
        if any(k in en_keys or k.startswith("en-") for k in tracks.keys()):
            return True
    return False


def download_single_video(
    video_id: str,
    out_dir: Path,
    min_duration: int,
    args: argparse.Namespace,
) -> tuple[bool, str]:
    """
    下载单个视频的 .info.json 和字幕（优先中文，无中文回退英文）。
    返回 (是否可记入断点续传 archive, 状态说明)。
    """
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    output_template = str(out_dir / "%(upload_date|00000000)s_%(id)s.%(ext)s")

    # 第一步：拉取 .info.json 并优先下载中文字幕
    cmd_zh = build_common_args(args) + [
        "--skip-download",
        "--write-info-json",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        ZH_SUB_LANGS,
        "--sub-format",
        "vtt/srt/best",
        "--match-filter",
        f"duration >= {min_duration}",
        "--sleep-subtitles",
        "2",
        "-o",
        output_template,
        video_url,
    ]

    proc = subprocess.run(cmd_zh, capture_output=True, text=True)
    combined_out = (proc.stdout + "\n" + proc.stderr).strip()

    if proc.returncode != 0:
        # 触发限流或网络异常时不写入 archive，方便下次续传重试
        err_preview = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "未知错误"
        return False, f"下载失败: {err_preview}"

    # 检查是否因时长不足被 --match-filter 跳过
    if "does not pass filter" in combined_out:
        return True, f"跳过（时长小于 {min_duration} 秒）"

    subs = find_subtitle_files(out_dir, video_id)
    if subs:
        sub_names = ", ".join(p.name for p in subs)
        return True, f"已下载中文字幕 ({sub_names})"

    # 第二步：无中文字幕时，检查是否有英文字幕并回退下载
    info_path = find_info_json(out_dir, video_id)
    if not has_english_subs_in_info(info_path):
        return True, "无中英文字幕（已保存 .info.json）"

    time.sleep(random.uniform(1.5, 3.0))
    cmd_en = build_common_args(args) + [
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        EN_SUB_LANGS,
        "--sub-format",
        "vtt/srt/best",
        "--sleep-subtitles",
        "2",
        "-o",
        output_template,
        video_url,
    ]
    proc_en = subprocess.run(cmd_en, capture_output=True, text=True)
    if proc_en.returncode != 0:
        err_preview = proc_en.stderr.strip().splitlines()[-1] if proc_en.stderr.strip() else "未知错误"
        return False, f"英文字幕回退下载失败: {err_preview}"

    subs = find_subtitle_files(out_dir, video_id)
    if subs:
        sub_names = ", ".join(p.name for p in subs)
        return True, f"已回退下载英文字幕 ({sub_names})"

    return True, "无可用中英文字幕（已保存 .info.json）"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="批量下载 YouTube 频道中英文字幕与 .info.json（支持跳过短视频、随机延迟与断点续传）"
    )
    parser.add_argument(
        "channel_url",
        help="YouTube 频道或播放列表 URL，例如 https://www.youtube.com/@handle/videos",
    )
    parser.add_argument(
        "--tab",
        choices=["videos", "streams"],
        default="videos",
        help="当输入频道首页 URL 时自动补全的标签页（默认: videos，直播回放用 streams）",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"输出目录（默认: {DEFAULT_OUT_DIR}）",
    )
    parser.add_argument(
        "--min-duration",
        type=int,
        default=180,
        help="跳过小于该时长（秒）的视频（默认: 180，即 3 分钟）",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=3.0,
        help="每个视频之间的最小随机延迟秒数（默认: 3.0）",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=8.0,
        help="每个视频之间的最大随机延迟秒数（默认: 8.0）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="仅处理前 N 期符合条件的未下载视频（0 表示不限制，测试时可设为 5）",
    )
    parser.add_argument(
        "--cookies",
        type=str,
        default="",
        help="可选：Netscape 格式 cookies.txt 文件路径（若遇风控可使用）",
    )
    parser.add_argument(
        "--cookies-from-browser",
        type=str,
        default="",
        help="可选：从本地浏览器读取 cookie（如 chrome / firefox）",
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
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_path = out_dir / ARCHIVE_FILENAME

    if args.min_delay > args.max_delay:
        args.min_delay, args.max_delay = args.max_delay, args.min_delay

    channel_url = normalize_channel_url(args.channel_url, tab=args.tab)
    downloaded_ids = load_archive(archive_path)

    videos = list_channel_videos(channel_url, args)
    print(f"[INFO] 频道共获取到 {len(videos)} 条视频记录")

    # 预过滤：跳过已在 archive 中的视频，以及明确小于 min_duration 的视频
    queue: list[dict] = []
    skipped_archive = 0
    skipped_short = 0

    for item in videos:
        vid = item["id"]
        if vid in downloaded_ids:
            skipped_archive += 1
            continue
        duration = item.get("duration")
        if duration is not None and duration < args.min_duration:
            skipped_short += 1
            continue
        queue.append(item)

    print(
        f"[INFO] 断点续传已跳过: {skipped_archive} 期 | "
        f"短视频(<{args.min_duration}s)已跳过: {skipped_short} 期 | "
        f"待处理: {len(queue)} 期"
    )

    if args.limit > 0:
        queue = queue[: args.limit]
        print(f"[INFO] 已启用 --limit {args.limit}，本次仅处理前 {len(queue)} 期")

    if not queue:
        print("[INFO] 没有需要下载的新视频，任务结束。")
        return

    success_count = 0
    fail_count = 0

    for idx, item in enumerate(queue, start=1):
        vid = item["id"]
        title = item.get("title") or vid
        duration = item.get("duration")
        dur_str = f"{int(duration // 60)}:{int(duration % 60):02d}" if duration else "未知"

        print(f"\n[{idx}/{len(queue)}] {title} ({vid}, 时长 {dur_str})")
        ok, msg = download_single_video(vid, out_dir, args.min_duration, args)
        if ok:
            append_archive(archive_path, vid)
            success_count += 1
            print(f"  -> [OK] {msg}")
        else:
            fail_count += 1
            print(f"  -> [FAIL] {msg}")

        if idx < len(queue):
            delay = random.uniform(args.min_delay, args.max_delay)
            print(f"  -> 随机等待 {delay:.1f} 秒防限流...")
            time.sleep(delay)

    print(
        f"\n[DONE] 本次运行完成：成功/跳过 {success_count} 期，失败 {fail_count} 期。"
        f"\n       输出目录: {out_dir}"
        f"\n       续传记录: {archive_path}"
    )


if __name__ == "__main__":
    main()
