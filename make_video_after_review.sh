#!/usr/bin/env bash
# make_video_after_review.sh
# 仅在【文稿全文审核通过 / 用户确认】后执行！
# 前台无缝串联：并发 TTS 配音(+SRT) -> Bing 近7天搜图(+SRT匹配) -> NVENC 成片渲染
# 消除阶段间后台轮询盲等与废弃的手动缩图步骤。

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="/home/yank/.local/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"

usage() {
  cat <<'EOF'
用法:
  bash make_video_after_review.sh <文稿.md路径> [--run-dir <目录>] [--queries "词1,词2,..."] [--max-materials 5]

说明:
  仅在文稿审核通过（或用户确认）后调用；前台依次执行：
    1) tts_cli/long_tts_with_srt.py  (并发配音 + 字幕)
    2) mk_video/photo_materials.py   (Bing 近7天宽屏新闻图 + SRT 匹配，无手动缩图)
    3) mk_video/build.py             (NVENC 渲染成片与封面，全屏 cover 位于字幕下方)
EOF
}

if [[ $# -lt 1 || "$1" == "-h" || "$1" == "--help" ]]; then
  usage
  exit 0
fi

ARTICLE="$1"
shift

RUN_DIR=""
QUERIES=""
MAX_MATERIALS="5"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --run-dir)
      RUN_DIR="${2:-}"
      shift 2
      ;;
    --queries)
      QUERIES="${2:-}"
      shift 2
      ;;
    --max-materials)
      MAX_MATERIALS="${2:-5}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "❌ 未知参数: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

cd "$REPO_DIR"

if [[ ! -f "$ARTICLE" ]]; then
  echo "❌ 找不到文稿文件: $ARTICLE" >&2
  exit 1
fi

if [[ -n "$RUN_DIR" ]]; then
  mkdir -p "$RUN_DIR"
fi

# 规范化输出文件前缀（去掉中英文标点与省略号，避免生成 0564_xxx....mp4）
STEM="$(python3 - "$ARTICLE" <<'PY'
import re, sys
from pathlib import Path
stem = Path(sys.argv[1]).stem
cleaned = re.sub(r'[，。！？、,.!?《》【】\[\]()（）"\'“”‘’…：:;；\\/*<>|]+', '', stem).strip('_ ')
print(cleaned or stem)
PY
)"

WAV_PATH="$REPO_DIR/mk_video/${STEM}.wav"
SRT_PATH="$REPO_DIR/mk_video/${STEM}.srt"
OUT_DIR="/mnt/d/Program Files/下载"
OUT_MP4="${OUT_DIR}/${STEM}.mp4"
OUT_PNG="${OUT_DIR}/${STEM}.png"

run_logged() {
  local log_name="$1"
  shift
  if [[ -n "$RUN_DIR" ]]; then
    "$@" 2>&1 | tee "$RUN_DIR/$log_name"
  else
    "$@"
  fi
}

T_ALL_START="$(date +%s)"
echo "🚀 [审后一键成片] 文稿: $ARTICLE"
echo "📌 输出前缀: $STEM"

# 清理 mk_video 下遗留的旧 wav/srt，确保 build.py 精确命中本次产物
rm -f "$REPO_DIR"/mk_video/*.wav "$REPO_DIR"/mk_video/*.srt

# ---------- 1. 并发 TTS 配音 + SRT ----------
T1_START="$(date +%s)"
echo "=== [1/3] 并发 TTS 配音与字幕 ==="
run_logged "tts.log" /usr/bin/python3 "$REPO_DIR/tts_cli/long_tts_with_srt.py" "$ARTICLE" "$WAV_PATH"
T1_END="$(date +%s)"
TTS_SEC=$((T1_END - T1_START))

if [[ ! -f "$WAV_PATH" || ! -f "$SRT_PATH" ]]; then
  echo "❌ TTS 未生成预期音频或字幕: $WAV_PATH / $SRT_PATH" >&2
  exit 1
fi

DURATION="$(ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "$WAV_PATH" 2>/dev/null || echo "0")"
echo "⏱ [1/3] 配音完成: ${TTS_SEC}s（音频时长 ${DURATION}s）"

# ---------- 2. Bing 近 7 天搜图 + SRT 匹配（不做手动缩图） ----------
T2_START="$(date +%s)"
echo "=== [2/3] Bing 近7天搜图与 SRT 匹配 ==="
MAT_CMD=(
  /usr/bin/python3 "$REPO_DIR/mk_video/photo_materials.py"
  --article "$ARTICLE"
  --output-dir "$REPO_DIR/mk_video/images"
  --srt "$SRT_PATH"
  --video-duration "$DURATION"
  --max-materials "$MAX_MATERIALS"
  --clean
)
if [[ -n "$QUERIES" ]]; then
  MAT_CMD+=(--queries "$QUERIES")
fi

if ! run_logged "materials.log" "${MAT_CMD[@]}"; then
  echo "⚠️ 搜图未获取到可用素材，将继续使用纯背景视频渲染。"
fi
T2_END="$(date +%s)"
MAT_SEC=$((T2_END - T2_START))
echo "⏱ [2/3] 搜图完成: ${MAT_SEC}s"

if [[ -n "$RUN_DIR" && -d "$REPO_DIR/mk_video/images" ]]; then
  rm -rf "$RUN_DIR/materials_used"
  mkdir -p "$RUN_DIR/materials_used"
  cp -f "$REPO_DIR"/mk_video/images/pic_* "$REPO_DIR/mk_video/images/materials.json" "$RUN_DIR/materials_used/" 2>/dev/null || true
fi

# ---------- 3. NVENC 成片渲染 + 封面 ----------
T3_START="$(date +%s)"
echo "=== [3/3] NVENC 渲染成片与封面 ==="
run_logged "build.log" /usr/bin/python3 "$REPO_DIR/mk_video/build.py"
T3_END="$(date +%s)"
BUILD_SEC=$((T3_END - T3_START))
TOTAL_SEC=$((T3_END - T_ALL_START))

if [[ ! -f "$OUT_MP4" ]]; then
  echo "❌ 未找到输出成片: $OUT_MP4" >&2
  exit 1
fi

SIZE_MB="$(python3 - "$OUT_MP4" <<'PY'
import os, sys
print(round(os.path.getsize(sys.argv[1]) / 1048576, 1))
PY
)"
echo "=========================================="
echo "✅ 成片完成: $OUT_MP4 (${SIZE_MB} MB)"
echo "📸 封面完成: $OUT_PNG"
echo "⏱ 耗时汇总: TTS=${TTS_SEC}s | Bing搜图=${MAT_SEC}s | 渲染=${BUILD_SEC}s | 合计=${TOTAL_SEC}s"
echo "=========================================="

if [[ -n "$RUN_DIR" ]]; then
  python3 - "$RUN_DIR/build_summary.json" "$ARTICLE" "$OUT_MP4" "$OUT_PNG" "$DURATION" "$SIZE_MB" "$TTS_SEC" "$MAT_SEC" "$BUILD_SEC" "$TOTAL_SEC" <<'PY'
import json, sys
from pathlib import Path
out = {
    "article": sys.argv[2],
    "video": sys.argv[3],
    "cover": sys.argv[4],
    "duration_seconds": round(float(sys.argv[5] or 0), 2),
    "size_mb": float(sys.argv[6]),
    "tts_seconds": int(sys.argv[7]),
    "materials_seconds": int(sys.argv[8]),
    "build_seconds": int(sys.argv[9]),
    "total_seconds": int(sys.argv[10]),
}
Path(sys.argv[1]).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
PY
fi
