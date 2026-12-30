# Bitfatty Trading Playbook（比特肥实盘操盘手册蒸馏库）

基于 **比特肥（`@bitfatty`）125 期 YouTube 直播回放**（`2025-10-05 ~ 2026-12-29`，清洗后约 **1,256,494 字**）本地 `mlx-whisper` 转写并逐批蒸馏而成的实盘操盘 SOP 与工具链。

> 仅供个人学习与交易复盘研究，不构成任何投资建议。高杠杆衍生品风险极高。

---

## 核心阅读入口

- **终极版全周期操盘圣经（推荐）**：[`04_playbook/bitfatty_execution_sop_v2.0.md`](./04_playbook/bitfatty_execution_sop_v2.0.md)
  - 覆盖 2025-10（1011 黑天鹅前夕/现场）+ 2026-03~12（3 月黄金暴跌 → 6 月破位 → 夏秋震荡 → 11 月大暴跌 → 12 月二探淘汰）
  - 含 12 套实战战法、EMA 成本共振参数、量化过滤指标、Bybit MT5 黄金手数阶梯与拆单磨损实测、四级硬熔断、18 笔真实案例总表
- **一页式开单速查卡**：[`04_playbook/bitfatty_quick_checklist.md`](./04_playbook/bitfatty_quick_checklist.md)
- **历史迭代版本**：
  - `bitfatty_playbook_v0.1.md`（首批 14 期总览）
  - `bitfatty_execution_sop_v0.1.md`（首批 14 期 SOP）
  - `bitfatty_execution_sop_v0.2.md`（32 期 SOP，含 11 月暴跌段）
  - `bitfatty_execution_sop_v1.0.md`（105 期 SOP，2026-05 ~ 2026-12）

---

## 目录结构

```text
.
├── 04_playbook/          # 最终蒸馏出的实盘操盘手册与一页式速查卡
├── 03_extracted/         # 逐批深度 SOP 提炼档案（40+ 份，可追溯每期来源与具体价位）
│   ├── p4_batch_*.md     # 2025-10（1011 黑天鹅）与 2026-03~05
│   ├── p3_batch_*.md     # 2026-05 ~ 2026-10
│   ├── p3_gapfill_9eps.md# 11~12 月 9 期补缺
│   ├── ops_batch_*.md    # 2026-10 ~ 2026-12（SOP 口径）
│   └── _part1_archive/   # 首批 14 期归档
└── scripts/              # 抓取、本地转写与清洗分批脚本
    ├── 01_fetch.py                 # yt-dlp 批量下载有字幕频道
    ├── 01_local_mac_transcribe.py  # Mac Apple Silicon (mlx-whisper) 本地批量转写
    ├── 01_vm_transcribe.py         # CPU faster-whisper 转写备选
    └── 02_batch.py                 # 字幕去重清洗、按日期排序并按 ~35,000 字分批
```

*(注：为保持仓库精简并避免上传大体积原始语料，`01_raw_subs/` 与 `02_batches/` 默认通过 `.gitignore` 忽略。)*

---

## 复现 / 增量更新流程

```bash
# 1. Mac Apple Silicon 本地批量转写直播回放（支持断点续传）
python3 scripts/01_local_mac_transcribe.py "https://www.youtube.com/@bitfatty/streams" --limit 50 --cookies-from-browser chrome

# 2. 清洗并按日期合并为 ~35,000 字/批 Markdown
python3 scripts/02_batch.py
```
