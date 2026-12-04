#@title 🎬 LevelZeroOne Viral Shorts Studio — All-in-One Master Single Cell (Colab + Kaggle)
#@markdown **Run this single cell to harvest fresh clips, curate with Dual Ollama VLMs, render 9:16 Remotion Shorts, and master audio to -14 LUFS.**

RUN_MODE = "Batch Produce Next Categories" #@param ["Batch Produce Next Categories", "Single Category Solo", "Self-Test Audit Only"]
BATCH_SIZE = 5 #@param {type:"integer"}
START_CATEGORY = "" #@param {type:"string"}
USE_GPU_NVENC = True #@param {type:"boolean"}
VLM1_MODEL = "qwen2.5vl:7b" #@param ["qwen2.5vl:7b"]
VLM2_MODEL = "minicpm-v:8b" #@param ["minicpm-v:8b", "llama3.2-vision:11b"]
MOUNT_GOOGLE_DRIVE = True #@param {type:"boolean"}
DRIVE_STUDIO_DIR = "/content/drive/MyDrive/LevelZeroOne_Factory" #@param {type:"string"}
GITHUB_REPO = "sp25126/compilation-AUTO" #@param {type:"string"}
ENABLE_GITHUB_SYNC = True #@param {type:"boolean"}
AUTO_DISCONNECT_AFTER_BATCH = False #@param {type:"boolean"}
GITHUB_TOKEN = "" #@param {type:"string"}
YT_COOKIES_TXT = "" #@param {type:"string"}

# ==============================================================================
# PHASE 1: ENVIRONMENT, REPO SYNC & HARDWARE ACCELERATION SETUP
# ==============================================================================
import os, sys, subprocess, shutil, pathlib, json, time, socket, glob
from IPython.display import Image as IPImage, display

print("⚡ [1/7] Initializing Environment & Hardware Acceleration...", flush=True)
os.environ["DEBIAN_FRONTEND"] = "noninteractive"
IS_KAGGLE = bool(os.environ.get("KAGGLE_KERNEL_RUN_TYPE") or os.path.exists("/kaggle/working"))
IS_COLAB = (not IS_KAGGLE) and bool(os.environ.get("COLAB_RELEASE_TAG") or os.environ.get("COLAB_GPU") or os.path.exists("/content"))
WORK_ROOT = pathlib.Path("/kaggle/working" if IS_KAGGLE else "/content")
print(f"   🌐 Platform: {'Kaggle' if IS_KAGGLE else ('Google Colab' if IS_COLAB else 'Linux')} | Root: {WORK_ROOT}", flush=True)

def _get_secret(key, default=""):
    if IS_KAGGLE:
        try:
            from kaggle_secrets import UserSecretsClient
            v = UserSecretsClient().get_secret(key)
            if v: return v.strip()
        except Exception:
            pass
    if IS_COLAB:
        try:
            from google.colab import userdata
            v = userdata.get(key)
            if v: return v.strip()
        except Exception:
            pass
    return os.environ.get(key, default).strip()

# 1a. GPU & NVENC Check
gpu_ok = False
try:
    smi = subprocess.run(["nvidia-smi"], capture_output=True, text=True)
    if smi.returncode == 0:
        for line in smi.stdout.splitlines()[:8]:
            if any(k in line for k in ["Tesla", "T4", "P100", "NVIDIA-SMI", "Driver"]):
                print(f"   🚀 GPU Active: {line.strip()}", flush=True)
        gpu_ok = True
except Exception:
    pass
if not gpu_ok:
    print("   ℹ️  Running in CPU Mode (multi-threaded libx264).", flush=True)

# 1b. Sync GitHub Repository
GITHUB_TOKEN = (GITHUB_TOKEN or "").strip() or _get_secret("GITHUB_TOKEN")
REPO_NAME = _get_secret("GITHUB_REPO", GITHUB_REPO)
if GITHUB_TOKEN:
    REPO_URL = f"https://{GITHUB_TOKEN}@github.com/{REPO_NAME}.git"
else:
    REPO_URL = f"https://github.com/{REPO_NAME}.git"
    ENABLE_GITHUB_SYNC = False

repo_dir = WORK_ROOT / "automation"
if not (repo_dir / ".git").exists():
    print(f"   📥 Cloning studio repository to {repo_dir}...", flush=True)
    subprocess.run(["git", "clone", "-q", REPO_URL, str(repo_dir)], check=True)
else:
    print(f"   🔄 Pulling latest studio updates in {repo_dir}...", flush=True)
    subprocess.run(["git", "-C", str(repo_dir), "fetch", "-q", "origin"], check=False)
    subprocess.run(["git", "-C", str(repo_dir), "reset", "-q", "--hard", "origin/main"], check=False)
os.chdir(str(repo_dir))
subprocess.run(["git", "config", "user.email", "universal-factory@levelzeroone.local"], check=False)
subprocess.run(["git", "config", "user.name", "LevelZeroOne Cloud Factory"], check=False)

# 1c. System Packages (Node 20, FFmpeg, zstd, Chromium libs)
if not shutil.which("node"):
    print("   📦 Installing Node 20, FFmpeg, zstd & Chromium libs...", flush=True)
    subprocess.run("curl -fsSL https://deb.nodesource.com/setup_20.x | bash - -qq", shell=True, check=True)
    subprocess.run("apt-get update -qq && apt-get install -y -qq nodejs ffmpeg zstd pciutils libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2 >/dev/null 2>&1", shell=True, check=True)
elif not shutil.which("ffmpeg") or not shutil.which("zstd"):
    subprocess.run("apt-get update -qq && apt-get install -y -qq ffmpeg zstd pciutils >/dev/null 2>&1", shell=True, check=True)

# 1d. Python & Node Dependencies
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--upgrade", "yt-dlp", "pytubefix", "bgutil-ytdlp-pot-provider", "pillow"], check=False)
if not (repo_dir / "node_modules").exists():
    print("   📦 Installing Remotion node_modules...", flush=True)
    subprocess.run(["npm", "ci", "--silent"], check=True)

# 1e. Install & Start Ollama + Pull Dual Heavy Vision Models
if not shutil.which("ollama"):
    print("   🧠 Installing Ollama...", flush=True)
    subprocess.run("curl -fsSL https://ollama.com/install.sh | sh", shell=True, check=True)
with socket.socket() as s:
    if s.connect_ex(("127.0.0.1", 11434)) != 0:
        subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(5)
print(f"   📥 Pulling Vision Models: {VLM1_MODEL} + {VLM2_MODEL}...", flush=True)
subprocess.run(["ollama", "pull", VLM1_MODEL], check=True)
subprocess.run(["ollama", "pull", VLM2_MODEL], check=True)

# 1f. Start bgutil PO-Token Server on 127.0.0.1:4416
pot_dir = WORK_ROOT / "bgutil-ytdlp-pot-provider"
with socket.socket() as s:
    if s.connect_ex(("127.0.0.1", 4416)) != 0:
        if not pot_dir.exists():
            subprocess.run(["git", "clone", "-q", "--single-branch", "--branch", "1.2.2", "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git", str(pot_dir)], check=True)
            subprocess.run(f"cd {pot_dir}/server && npm ci --silent && npx tsc", shell=True, check=True)
        subprocess.Popen(["node", f"{pot_dir}/server/build/main.js"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("   🛡️  PO-Token Server ACTIVE on 127.0.0.1:4416", flush=True)

# 1g. Configure NVENC & Cookies
res_enc = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
if "h264_nvenc" in res_enc.stdout and gpu_ok and USE_GPU_NVENC:
    print("   ⚡ Hardware NVENC Encoder ACTIVE!", flush=True)
    os.environ["USE_GPU_NVENC"] = "1"
else:
    print("   ⚙️  Software CPU Encoder ACTIVE (libx264).", flush=True)
    os.environ["USE_GPU_NVENC"] = "0"

cookies_val = (YT_COOKIES_TXT or "").strip() or _get_secret("YT_COOKIES_TXT")
if cookies_val:
    pathlib.Path("config").mkdir(parents=True, exist_ok=True)
    pathlib.Path("config/cookies.txt").write_text(cookies_val, encoding="utf-8")
    print("   🍪 Loaded YouTube cookies.txt from Secrets/Form.", flush=True)

# ==============================================================================
# PHASE 2: PERSISTENT MEMORY & STATE MERGE
# ==============================================================================
print("\n💾 [2/7] Synchronizing Persistent Memory & Cloud Storage...", flush=True)
def _load_json_list(p):
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []

if IS_COLAB and MOUNT_GOOGLE_DRIVE:
    from google.colab import drive
    drive.mount("/content/drive")
    studio_dir = pathlib.Path(DRIVE_STUDIO_DIR)
elif IS_KAGGLE:
    studio_dir = pathlib.Path("/kaggle/working/LevelZeroOne_Factory")
else:
    studio_dir = repo_dir / "output" / "universal_factory"

out_dir = studio_dir / "output"
mem_dir = studio_dir / "memory"
out_dir.mkdir(parents=True, exist_ok=True)
mem_dir.mkdir(parents=True, exist_ok=True)

for fname in ["used_clips_registry.json", "used_dhashes.json"]:
    merged = sorted(set(_load_json_list(repo_dir / fname)) | set(_load_json_list(mem_dir / fname)))
    (repo_dir / fname).write_text(json.dumps(merged, indent=2), encoding="utf-8")

# Copy Drive/Kaggle cookies if present
for c_cand in [studio_dir / "config" / "cookies.txt", studio_dir / "cookies.txt", studio_dir / "www.youtube.com_cookies.txt"]:
    if c_cand.exists() and not pathlib.Path("config/cookies.txt").exists():
        pathlib.Path("config").mkdir(parents=True, exist_ok=True)
        shutil.copy2(c_cand, "config/cookies.txt")
        print(f"   🍪 Synced cookies from {c_cand}", flush=True)

# ==============================================================================
# PHASE 3: PRODUCTION DASHBOARD
# ==============================================================================
subprocess.run([sys.executable, "colab/colab_pipeline_runner.py", "--self-test"], check=True)
completed_file = pathlib.Path("output/colab_completed_categories.json")
done_cats = _load_json_list(completed_file)
print(f"\n🎛️ [3/7] Production Dashboard Active:", flush=True)
print(f"   • Working Directory: {os.getcwd()}", flush=True)
print(f"   • Run Mode: {RUN_MODE} (Batch={BATCH_SIZE})", flush=True)
print(f"   • Completed Categories: {len(done_cats)} / 61", flush=True)
print(f"   • Output Directory: {out_dir}", flush=True)

# ==============================================================================
# PHASE 4: EXECUTION, RENDERING & EBU R128 MASTERING
# ==============================================================================
if RUN_MODE != "Self-Test Audit Only":
    print("\n🚀 [4/7] Running Automated Viral Shorts Factory...", flush=True)
    eff_batch = 1 if RUN_MODE == "Single Category Solo" else int(BATCH_SIZE)
    cmd = [
        sys.executable, "colab/colab_pipeline_runner.py",
        "--batch-size", str(eff_batch),
        "--vlm1", VLM1_MODEL,
        "--vlm2", VLM2_MODEL,
        "--out-dir", str(out_dir),
    ]
    if START_CATEGORY.strip():
        cmd += ["--start-category", START_CATEGORY.strip()]
    if not ENABLE_GITHUB_SYNC:
        cmd.append("--no-github-sync")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in proc.stdout:
        print(line, end="", flush=True)
    if proc.wait() != 0:
        raise RuntimeError(f"Batch runner exited with code {proc.returncode}")

# Mirror memory back to persistent storage
for fname in ["used_clips_registry.json", "used_dhashes.json", "pipeline_history.json"]:
    p = repo_dir / fname
    if p.exists():
        shutil.copy2(p, mem_dir / fname)

# ==============================================================================
# PHASE 5: INLINE PROOF SHEET GALLERY
# ==============================================================================
print("\n📸 [5/7] Visual QA Proof Sheets:", flush=True)
proofs = sorted(out_dir.glob("*_qa_sheet.jpg"))
for p in proofs[-5:]:
    print(f"🎬 Contact Sheet: {p.name}", flush=True)
    try:
        display(IPImage(filename=str(p), width=540))
    except Exception:
        pass

# ==============================================================================
# PHASE 6: GENERATED VIDEOS & SEO METADATA SUMMARY
# ==============================================================================
print("\n📅 [6/7] Mastered Videos & Multi-Platform Metadata:", flush=True)
for m in sorted(out_dir.glob("*_metadata.json")):
    try:
        d = json.loads(m.read_text(encoding="utf-8"))
        print(f"   • {d.get('sub_category_id')}: {d.get('youtube', {}).get('title')} -> {d.get('video_path')}", flush=True)
    except Exception:
        pass

# ==============================================================================
# PHASE 7: SESSION CLEANUP & OPTIONAL AUTO-DISCONNECT
# ==============================================================================
print("\n⚡ [7/7] Studio Session Complete!", flush=True)
subprocess.run(["nvidia-smi"], check=False)
if AUTO_DISCONNECT_AFTER_BATCH and IS_COLAB:
    print("   💤 Auto-disconnect enabled. Unassigning GPU runtime in 10s...", flush=True)
    time.sleep(10)
    try:
        from google.colab import runtime
        runtime.unassign()
    except Exception:
        pass