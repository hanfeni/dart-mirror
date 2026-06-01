#!/usr/bin/env bash
#
# run-dart-mirror.sh — DART Mirror 본 배치 실행 스크립트 (cron 친화)
#
# 규칙(CLAUDE.md): 캐시 제거 + 패키지 버전 체크 + 기존 프로세스 kill 포함.
# 동작:
#   - flock 으로 단일 인스턴스 보장(어제 배치가 안 끝났으면 skip, exit 0).
#   - 기존 02_run_batch.py 프로세스 kill(중복 방지).
#   - __pycache__ 정리 + 필수 패키지 import 체크.
#   - batch 실행(일일 한도 도달 시 graceful stop, exit 0).
#   - 로그를 logs/run-YYYYMMDD.log 에 누적(KST).
#
# 사용:
#   ./run-dart-mirror.sh                 # full 모드
#   ./run-dart-mirror.sh incremental     # 증분 모드
#   ./run-dart-mirror.sh smoke 00126380,00369657,01170962   # 1% smoke(slice 10)
#
# cron 예(매일 00:10 KST, 한도 리셋 직후):
#   10 0 * * * cd /path/to/dart-mirror && ./run-dart-mirror.sh >> logs/cron.log 2>&1

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

MODE="${1:-full}"
SAMPLE="${2:-}"

PYTHON="${DART_PYTHON:-python3}"
LOCKFILE="$ROOT/.dart-mirror.lock"
LOGDIR="$ROOT/logs"
mkdir -p "$LOGDIR"
TODAY="$(TZ=Asia/Seoul date +%Y%m%d)"
LOGFILE="$LOGDIR/run-$TODAY.log"

log() { echo "[$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')] $*" | tee -a "$LOGFILE"; }

# --- 단일 인스턴스(PID 락파일: macOS·Linux 공통, flock 불필요) ---
# 락파일에 실행 중 PID 를 기록. 이미 있으면 그 PID 가 살아있는지 확인해
# 살아있으면 skip(중복 방지), 죽었으면(stale) 인수한다.
if [ -f "$LOCKFILE" ]; then
  OLD_PID="$(cat "$LOCKFILE" 2>/dev/null || echo "")"
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    log "다른 인스턴스(PID $OLD_PID) 실행 중 — skip"
    exit 0
  fi
  log "stale lock(PID $OLD_PID) 정리 후 인수"
fi
echo "$$" > "$LOCKFILE"
# 종료 시(정상/에러/시그널) 락파일 정리.
trap 'rm -f "$LOCKFILE"' EXIT INT TERM

# --- 기존 프로세스 kill(중복 방지) ---
pkill -f "02_run_batch.py" 2>/dev/null || true

# --- 캐시 정리 ---
find "$ROOT/scripts" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

# --- 패키지 버전 체크 ---
log "패키지 체크..."
"$PYTHON" - <<'PY' || { echo "필수 패키지 누락 — pip install requests pandas pyarrow"; exit 1; }
import requests, pandas, pyarrow
print(f"  requests {requests.__version__} / pandas {pandas.__version__} / pyarrow {pyarrow.__version__}")
PY

# --- .env(DART_API_KEY) 확인 ---
if [ ! -f "$ROOT/.env" ] || ! grep -q "DART_API_KEY=" "$ROOT/.env"; then
  log "[에러] .env 에 DART_API_KEY 없음"
  exit 1
fi

# --- 실행 ---
if [ "$MODE" = "smoke" ]; then
  log "1% smoke 실행: $SAMPLE"
  "$PYTHON" scripts/02_run_batch.py --mode full --sample-corp-codes "$SAMPLE" 2>&1 | tee -a "$LOGFILE"
else
  log "본 배치 실행: mode=$MODE"
  "$PYTHON" scripts/02_run_batch.py --mode "$MODE" 2>&1 | tee -a "$LOGFILE"
fi

CODE=${PIPESTATUS[0]}
log "종료 exit=$CODE"
exit "$CODE"
