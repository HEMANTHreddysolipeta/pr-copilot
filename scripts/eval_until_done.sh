#!/usr/bin/env bash
# Keep resuming the benchmark on the free tier until no case has an error.
cd "$(dirname "$0")/.."
export PRC_PROVIDERS=groq PRC_ONLY_MODELS=openai/gpt-oss-120b PYTHONUTF8=1
for i in $(seq 1 60); do
  echo "=== round $i $(date) ==="
  ./.venv/Scripts/python -W ignore -m evals.run_eval --set hard --modes baseline,full --resume
  ./.venv/Scripts/python -W ignore -m evals.run_eval --modes baseline,full --resume > .prcopilot/last_all.txt 2>&1
  cat .prcopilot/last_all.txt | tail -9
  if ! grep -q " ERR " .prcopilot/last_all.txt; then echo "ALL DONE"; exit 0; fi
  sleep 900
done
