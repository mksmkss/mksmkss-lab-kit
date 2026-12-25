#!/bin/bash
# 長い実験を、ログつきで回すための雛形。コピーして、実験名とコマンドを書き換えて使う。
#   cp scripts/_run_template.sh scripts/run_<実験名>.sh
# 実行: bash scripts/run_<実験名>.sh
#
# 残るもの: logs/<実験名>/<日時>.log(出力)、先頭に git の版と設定、末尾に終了コードと日時。
# 終了コードを残すので、後続の処理(評価など)が「前の処理が成功したか」を grep で確かめられる。
set -u

NAME="experiment"   # 実験名(results/<実験名>/ と同じにする)
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG_DIR="$ROOT/logs/$NAME"
LOG="$LOG_DIR/$(date +%Y%m%d-%H%M%S).log"
mkdir -p "$LOG_DIR"

{
  echo "# start: $(date)"
  echo "# git: $(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo "(コミットなし)") $(git -C "$ROOT" status --porcelain | wc -l | tr -d ' ') 件の未コミット"
  echo "# args: $*"
  cd "$ROOT" || exit 1
  # ↓ ここに実験のコマンドを書く(コードの先頭の docstring に、確かめたいことと手順を書いておく)
  uv run python notebooks/your_experiment.py "$@"
  echo "# exit=$? $(date)"
} 2>&1 | tee "$LOG"
