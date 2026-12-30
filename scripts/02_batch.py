#!/usr/bin/env python3
"""
02_batch.py - 清洗字幕并按日期排序合并为 Markdown 批次文件

功能特性：
- 清洗 VTT / SRT 时间轴、HTML/样式标签与 YouTube 滚动字幕重复行
- 按视频发布日期（upload_date）从旧到新排序
- 自动标注每期视频的标题、日期、时长、语言与原链接
- 按约 35,000 字/批合并输出到 02_batches/batch_01.md, batch_02.md...（单期不拆分）
"""

import argparse
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_RAW_DIR = BASE_DIR / "01_raw_subs"
DEFAULT_OUT_DIR = BASE_DIR / "02_batches"

# 字幕语言优先级（越靠前优先级越高）
LANG_PRIORITY = [
    "zh-Hans",
    "zh-CN",
    "zh",
    "zh-orig",
    "zh-Hant",
    "zh-TW",
    "zh-HK",
    "zh-SG",
    "en",
    "en-orig",
    "en-US",
    "en-GB",
]

TIMESTAMP_RE = re.compile(
    r"^\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}\s*-->\s*\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}"
)
INLINE_TAG_RE = re.compile(r"<[^>]+>")
MULTI_SPACE_RE = re.compile(r"\s+")
ASCII_BOUNDARY_RE = re.compile(r"[A-Za-z0-9]")

# Whisper 静音段常见幻觉水印
HALLUCINATION_RE = re.compile(
    r"(?:请不吝点赞\s*订阅\s*转发\s*打赏支持明镜与点点栏目|"
    r"字幕志愿者\s*[^\s，。,.]{1,8}|"
    r"谢谢观看|感谢观看|明镜与点点栏目)"
)


@dataclass
class Episode:
    video_id: str
    title: str
    upload_date: str  # YYYYMMDD
    duration: int
    webpage_url: str
    lang: str
    text: str

    @property
    def formatted_date(self) -> str:
        if len(self.upload_date) == 8 and self.upload_date.isdigit():
            return f"{self.upload_date[:4]}-{self.upload_date[4:6]}-{self.upload_date[6:]}"
        return self.upload_date or "未知日期"

    @property
    def formatted_duration(self) -> str:
        if self.duration <= 0:
            return "未知"
        hours, rem = divmod(self.duration, 3600)
        mins, secs = divmod(rem, 60)
        if hours > 0:
            return f"{hours}:{mins:02d}:{secs:02d}"
        return f"{mins}:{secs:02d}"

    def to_markdown(self) -> str:
        header = (
            f"## [{self.formatted_date}] {self.title}\n\n"
            f"- **发布日期**: {self.formatted_date}\n"
            f"- **时长**: {self.formatted_duration}\n"
            f"- **字幕语言**: {self.lang}\n"
            f"- **视频链接**: {self.webpage_url}\n\n"
        )
        return header + self.text.strip() + "\n"


def extract_lang_from_filename(sub_path: Path, video_id: str) -> str:
    """从文件名如 20240101_<id>.zh-Hans.vtt 中提取语言代码。"""
    name = sub_path.name
    marker = f"{video_id}."
    idx = name.find(marker)
    if idx != -1:
        rest = name[idx + len(marker) :]
        parts = rest.split(".")
        if len(parts) >= 2:
            return ".".join(parts[:-1])
    return "unknown"


def lang_rank(lang: str) -> tuple[int, str]:
    lower_map = {k.lower(): i for i, k in enumerate(LANG_PRIORITY)}
    l = lang.lower()
    if l in lower_map:
        return (lower_map[l], l)
    if l.startswith("zh"):
        return (len(LANG_PRIORITY), l)
    if l.startswith("en"):
        return (len(LANG_PRIORITY) + 1, l)
    return (len(LANG_PRIORITY) + 2, l)


def pick_best_subtitle(raw_dir: Path, video_id: str) -> Optional[tuple[Path, str]]:
    candidates: list[tuple[tuple[int, str], Path, str]] = []
    for ext in ("*.vtt", "*.srt"):
        for p in raw_dir.glob(ext):
            if f"_{video_id}." in p.name or p.name.startswith(f"{video_id}."):
                lang = extract_lang_from_filename(p, video_id)
                candidates.append((lang_rank(lang), p, lang))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], 0 if x[1].suffix == ".vtt" else 1))
    _, best_path, best_lang = candidates[0]
    return best_path, best_lang


def find_overlap_length(prev: str, curr: str, min_overlap: int = 4) -> int:
    """检测 prev 尾部与 curr 头部是否存在滚动重叠，返回最大重叠字符数。"""
    max_len = min(len(prev), len(curr))
    for k in range(max_len, min_overlap - 1, -1):
        if prev.endswith(curr[:k]):
            return k
    return 0


def join_with_smart_spacing(parts: list[str]) -> str:
    """中文直接拼接，英文/数字边界自动补空格。"""
    if not parts:
        return ""
    out = parts[0]
    for nxt in parts[1:]:
        if not nxt:
            continue
        if (
            out
            and ASCII_BOUNDARY_RE.match(out[-1])
            and ASCII_BOUNDARY_RE.match(nxt[0])
        ):
            out += " " + nxt
        else:
            out += nxt
    return out


def clean_subtitle_file(sub_path: Path, paragraph_chars: int = 350) -> str:
    """清洗 VTT/SRT 字幕的时间轴、标签、滚动重复行，并组织成易读段落。"""
    raw = sub_path.read_text(encoding="utf-8", errors="ignore")
    lines = raw.splitlines()

    cleaned_lines: list[str] = []
    skip_block = False

    for raw_line in lines:
        line = raw_line.strip()

        # 跳过 VTT 头部和 NOTE/STYLE/REGION 块
        if not line:
            skip_block = False
            continue
        if line.startswith(("WEBVTT", "Kind:", "Language:")):
            continue
        if line.startswith(("NOTE", "STYLE", "REGION")):
            skip_block = True
            continue
        if skip_block:
            continue

        # 跳过纯数字序号（SRT）和时间戳行
        if line.isdigit():
            continue
        if TIMESTAMP_RE.match(line):
            continue

        # 去除行内时间戳标签 <00:00:01.000><c>...</c> 及 HTML 实体
        line = INLINE_TAG_RE.sub("", line)
        line = html.unescape(line)
        line = HALLUCINATION_RE.sub("", line)
        line = MULTI_SPACE_RE.sub(" ", line).strip()
        if not line:
            continue

        # 去除滚动字幕的完全重复行（检查最近 4 行窗口）
        if line in cleaned_lines[-4:]:
            continue

        if cleaned_lines:
            prev = cleaned_lines[-1]
            # 当前行是上一行的增量扩展（逐字补全）-> 覆盖上一行
            if line.startswith(prev):
                cleaned_lines[-1] = line
                continue
            # 当前行完全包含在上一行内 -> 跳过
            if line in prev:
                continue
            # 检测首尾部分重叠（滚动窗口截断）
            overlap = find_overlap_length(prev, line, min_overlap=4)
            if overlap > 0:
                remainder = line[overlap:].strip()
                if not remainder:
                    continue
                line = remainder

        cleaned_lines.append(line)

    # 将短句合并为适中长度的段落，便于阅读与大模型蒸馏
    paragraphs: list[str] = []
    buf: list[str] = []
    buf_len = 0

    for line in cleaned_lines:
        buf.append(line)
        buf_len += len(line)
        if buf_len >= paragraph_chars:
            paragraphs.append(join_with_smart_spacing(buf))
            buf = []
            buf_len = 0

    if buf:
        paragraphs.append(join_with_smart_spacing(buf))

    return "\n\n".join(paragraphs)


def load_episodes(raw_dir: Path, min_duration: int) -> tuple[list[Episode], int, int]:
    """扫描 raw_dir 下所有 .info.json 并匹配最佳字幕。"""
    episodes: list[Episode] = []
    skipped_no_sub = 0
    skipped_short = 0

    info_files = sorted(raw_dir.glob("*.info.json"))
    for info_path in info_files:
        try:
            meta = json.loads(info_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        video_id = meta.get("id")
        if not video_id:
            continue

        duration = int(meta.get("duration") or 0)
        if duration > 0 and duration < min_duration:
            skipped_short += 1
            continue

        best = pick_best_subtitle(raw_dir, video_id)
        if not best:
            skipped_no_sub += 1
            continue

        sub_path, lang = best
        cleaned_text = clean_subtitle_file(sub_path)
        if not cleaned_text.strip():
            skipped_no_sub += 1
            continue

        upload_date = str(meta.get("upload_date") or "00000000")
        title = str(meta.get("title") or video_id).strip()
        webpage_url = str(
            meta.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"
        )

        episodes.append(
            Episode(
                video_id=video_id,
                title=title,
                upload_date=upload_date,
                duration=duration,
                webpage_url=webpage_url,
                lang=lang,
                text=cleaned_text,
            )
        )

    # 按发布日期从旧到新排序（日期相同按 video_id 稳定排序）
    episodes.sort(key=lambda ep: (ep.upload_date, ep.video_id))
    return episodes, skipped_no_sub, skipped_short


def write_batches(
    episodes: list[Episode],
    out_dir: Path,
    target_chars: int,
) -> list[tuple[Path, list[Episode], int]]:
    out_dir.mkdir(parents=True, exist_ok=True)

    # 清理旧的 batch_*.md，避免残留过期分批文件
    for old_file in out_dir.glob("batch_*.md"):
        old_file.unlink()

    batches: list[list[Episode]] = []
    current_batch: list[Episode] = []
    current_chars = 0

    for ep in episodes:
        ep_md = ep.to_markdown()
        ep_len = len(ep_md)

        if current_batch and (current_chars + ep_len > target_chars):
            batches.append(current_batch)
            current_batch = [ep]
            current_chars = ep_len
        else:
            current_batch.append(ep)
            current_chars += ep_len

    if current_batch:
        batches.append(current_batch)

    results: list[tuple[Path, list[Episode], int]] = []
    for idx, batch_eps in enumerate(batches, start=1):
        batch_path = out_dir / f"batch_{idx:02d}.md"
        date_start = batch_eps[0].formatted_date
        date_end = batch_eps[-1].formatted_date

        body_sections = [ep.to_markdown() for ep in batch_eps]
        body_text = "\n---\n\n".join(body_sections)
        total_chars = len(body_text)

        toc_lines = [
            f"- [{ep.formatted_date}] {ep.title} ({len(ep.text):,} 字)"
            for ep in batch_eps
        ]
        header = (
            f"# Batch {idx:02d} ({date_start} ~ {date_end})\n\n"
            f"- **包含期数**: {len(batch_eps)} 期\n"
            f"- **正文总字数**: 约 {total_chars:,} 字\n\n"
            f"### 本批目录\n\n"
            + "\n".join(toc_lines)
            + "\n\n---\n\n"
        )

        batch_path.write_text(header + body_text, encoding="utf-8")
        results.append((batch_path, batch_eps, total_chars))

    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="清洗字幕并按发布日期从旧到新合并为 Markdown 批次文件"
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help=f"原始字幕与 .info.json 目录（默认: {DEFAULT_RAW_DIR}）",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"批次 Markdown 输出目录（默认: {DEFAULT_OUT_DIR}）",
    )
    parser.add_argument(
        "--target-chars",
        type=int,
        default=35000,
        help="每个批次文件的目标字数（默认: 35000）",
    )
    parser.add_argument(
        "--min-duration",
        type=int,
        default=180,
        help="过滤小于该时长（秒）的视频（默认: 180）",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    episodes, skipped_no_sub, skipped_short = load_episodes(
        args.raw_dir, args.min_duration
    )

    if not episodes:
        print(
            f"[WARN] 在 {args.raw_dir} 中未找到有效字幕文件。"
            f"（无字幕跳过: {skipped_no_sub}，短视频跳过: {skipped_short}）"
        )
        return

    results = write_batches(episodes, args.out_dir, args.target_chars)
    total_chars = sum(c for _, _, c in results)

    print(
        f"[DONE] 共清洗 {len(episodes)} 期视频字幕（总计约 {total_chars:,} 字），"
        f"无字幕跳过 {skipped_no_sub} 期，短视频跳过 {skipped_short} 期。"
    )
    print(f"       已生成 {len(results)} 个批次文件到 {args.out_dir}:\n")
    for batch_path, batch_eps, chars in results:
        d_start = batch_eps[0].formatted_date
        d_end = batch_eps[-1].formatted_date
        print(
            f"  - {batch_path.name}: {len(batch_eps):2d} 期 | "
            f"{d_start} ~ {d_end} | 约 {chars:,} 字"
        )


if __name__ == "__main__":
    main()
