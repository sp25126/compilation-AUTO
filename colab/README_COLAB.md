# LevelZeroOne 61-Category Colab Factory (Free T4 GPU)

## Quick Start
1. Push this repository (including `public/audio/stems/`, `src/remotion/`, `used_clips_registry.json`, and `colab/`) to a private GitHub repository.
2. Open Google Colab (`https://colab.research.google.com/`), choose **File -> Upload notebook**, and upload `colab/LevelZeroOne_61Category_Factory.ipynb`.
3. Select **Runtime -> Change runtime type -> T4 GPU**.
4. In Colab **Secrets** (key icon on the left sidebar), add:
   - `GITHUB_TOKEN`: Personal Access Token with `repo` read/write scope (for automatic memory sync of `used_clips_registry.json` & `used_dhashes.json`).
   - `GITHUB_REPO`: e.g. `username/levelzeroone-automation`.
5. Run the notebook sections in order (recommended `BATCH_SIZE = 5` per free T4 session).

## How Memory & Space Stay Clean
- **Dual Heavy VLM Isolation:** `Qwen2.5-VL-7B` (Curator) and `MiniCPM-V-2.6` (Verifier/Ranker) each run in separate subprocesses with 4-bit NF4 quantization. When each subprocess exits, 100% of CUDA VRAM is reclaimed before `h264_nvenc` + Remotion `--gl=angle` starts.
- **Disk Protection:** HuggingFace model cache (`~/.cache/huggingface/hub`), raw harvested clips, and unmastered `*_raw.mp4` files are purged after each category passes QA, keeping Colab disk well within the free tier limit.
- **Zero Clip Repetition:** Both `used_clips_registry.json` (video IDs) and `used_dhashes.json` (perceptual frame hashes) are synced back to GitHub after every completed video.
