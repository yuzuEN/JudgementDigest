#!/usr/bin/env bash
# 從 Hugging Face 私人 repo 下載刑事罪名、法條、刑度 SVM（criminal_v1）與相似判決檢索（retrieval_criminal_v2：全文只依當事人欄位＋人名辨識遮名）到 artifacts/。
# 後端有 retrieval_criminal_v2 就讀它，沒有時退回舊的 retrieval_criminal_v1（HF 上仍保留，不再下載）。
# 要先加入 JudgementDigest 組織並 hf auth login；沒改過的檔案會沿用快取，不會重新下載。
#
#   bash scripts/sync_criminal_models.sh                         # 最新版
#   JD_HF_REVISION=<commit> bash scripts/sync_criminal_models.sh # 部署時固定某一版
#
# 刑度 ELECTRA（criminal_term）用 scripts/sync_criminal_term.sh。
# 下載位置跟著 config.py：有設 JD_ARTIFACTS_DIR 就放那裡，否則放 repo 根目錄的 artifacts/。
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
# 每個資料夾各下載一次：hf 0.x 的 --include 寫好幾次時只有最後一個有效（1.x 則全部有效），分開寫兩種版本都對
for folder in criminal_v1 retrieval_criminal_v2; do
  hf download JudgementDigest/judgementdigest-artifacts \
    --revision "${JD_HF_REVISION:-main}" \
    --include "$folder/**" \
    --local-dir "${JD_ARTIFACTS_DIR:-$project_root/artifacts}" \
    "$@"
done
