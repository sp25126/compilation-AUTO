"""
LevelZeroOne 61-Category Automated Video Factory (Google Colab T4 GPU Runner)
=============================================================================
Modular engine for:
1. GitHub Memory Sync (used_clips_registry.json, used_dhashes.json, pipeline_history.json)
2. All 61-Category Tracking & Stem Fallback Resolution
3. Multi-Platform Deduplicated Harvesting (YouTube Shorts + Reddit v.redd.it/Streamable/Imgur)
4. 2fps Contact Sheet Generation
5. Dual Local Heavy VLM Curation in isolated subprocesses (100% VRAM eviction before render)
6. NVENC Clip Normalization + Remotion RankingShort Render + EBU R128 QA Gate
"""

import argparse
import gc
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
REGISTRY_PATH = BASE_DIR / "src" / "pipeline" / "master_category_registry.json"
USED_CLIPS_PATH = BASE_DIR / "used_clips_registry.json"
USED_DHASHES_PATH = BASE_DIR / "used_dhashes.json"
HISTORY_PATH = BASE_DIR / "pipeline_history.json"
COMPLETED_CATS_PATH = BASE_DIR / "output" / "colab_completed_categories.json"
STEMS_DIR = BASE_DIR / "public" / "audio" / "stems"

# Fallback stem mapping by niche for the 8 subcategories without dedicated *_music_bed.mp3
NICHE_STEM_FALLBACK = {
    "human_fails": "battling_gravity_losing_music_bed.mp3",
    "instant_karma": "karma_comedy_master.mp3",
    "funny_animals": "animal_funny_moments_music_bed.mp3",
    "nature_weather": "ice_driveway_slides_music_bed.mp3",
    "aura_debt": "one_million_aura_loss_music_bed.mp3",
    "sports_bloopers": "referee_collisions_music_bed.mp3",
    "npc_glitches": "unrendered_game_npcs_music_bed.mp3",
    "workplace_disasters": "forklift_domino_disasters_music_bed.mp3",
    "extreme_luck": "unintentional_hero_catches_music_bed.mp3",
    "gym_bloopers": "treadmill_slingshots_music_bed.mp3",
    "wholesome_romance": "crush_confession_reactions_music_bed.mp3",
}


class GitHubMemorySync:
    """Keeps zero-repetition registries synchronized with GitHub across Colab sessions."""

    def __init__(self, repo_dir: Path = BASE_DIR, enabled: bool = True):
        self.repo_dir = Path(repo_dir)
        self.enabled = enabled

    def _run_git(self, args: List[str]) -> Tuple[int, str, str]:
        res = subprocess.run(
            ["git", "-C", str(self.repo_dir)] + args,
            capture_output=True,
            text=True,
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()

    def pull(self) -> bool:
        if not self.enabled:
            return True
        code, out, err = self._run_git(["pull", "--rebase", "--autostash"])
        if code != 0:
            print(f"[GitHubSync] Warning during pull: {err}")
            return False
        print(f"[GitHubSync] Pulled latest memory state: {out}")
        return True

    def push_memory(self, category_id: str) -> bool:
        if not self.enabled:
            return True
        files_to_add = [
            "used_clips_registry.json",
            "used_dhashes.json",
            "pipeline_history.json",
            "output/colab_completed_categories.json",
        ]
        existing = [f for f in files_to_add if (self.repo_dir / f).exists()]
        if not existing:
            return True
        self._run_git(["add"] + existing)
        code, out, err = self._run_git(
            ["commit", "-m", f"chore(colab-sync): completed {category_id}"]
        )
        if code != 0 and "nothing to commit" not in out.lower() and "nothing to commit" not in err.lower():
            print(f"[GitHubSync] Commit note: {err or out}")
        p_code, p_out, p_err = self._run_git(["push"])
        if p_code != 0:
            print(f"[GitHubSync] Warning during push: {p_err}")
            return False
        print(f"[GitHubSync] Synced memory to GitHub for {category_id}")
        return True


class CategoryTracker:
    """Manages all 61 subcategories, audio stem resolution, and completion state."""

    def __init__(self):
        with open(REGISTRY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.subcategories: Dict[str, dict] = data.get("subcategories", {})

    def resolve_stem(self, cat_id: str) -> str:
        dedicated = STEMS_DIR / f"{cat_id}_music_bed.mp3"
        if dedicated.exists():
            return f"audio/stems/{cat_id}_music_bed.mp3"
        niche = self.subcategories.get(cat_id, {}).get("niche", "human_fails")
        fallback_name = NICHE_STEM_FALLBACK.get(niche, "karma_comedy_master.mp3")
        if (STEMS_DIR / fallback_name).exists():
            return f"audio/stems/{fallback_name}"
        # Final safety fallback: first available stem in directory
        stems = sorted(STEMS_DIR.glob("*.mp3"))
        if not stems:
            raise FileNotFoundError(f"No audio stems found in {STEMS_DIR}")
        return f"audio/stems/{stems[0].name}"

    def get_completed(self) -> List[str]:
        if COMPLETED_CATS_PATH.exists():
            try:
                with open(COMPLETED_CATS_PATH, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return []
        return []

    def mark_completed(self, cat_id: str):
        COMPLETED_CATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        completed = self.get_completed()
        if cat_id not in completed:
            completed.append(cat_id)
        with open(COMPLETED_CATS_PATH, "w", encoding="utf-8") as f:
            json.dump(completed, f, indent=2)
        with open(HISTORY_PATH, "w", encoding="utf-8") as f:
            json.dump({"lastExecutedSubCategoryId": cat_id}, f, indent=2)

    def get_queue(self, start_category: Optional[str] = None, batch_size: int = 5) -> List[str]:
        completed = set(self.get_completed())
        all_ids = list(self.subcategories.keys())
        if start_category and start_category in all_ids:
            idx = all_ids.index(start_category)
            all_ids = all_ids[idx:] + all_ids[:idx]
        pending = [cid for cid in all_ids if cid not in completed]
        return pending[:batch_size]


def compute_video_dhash(video_path: str) -> str:
    """Computes a 64-bit perceptual difference hash on the mid-frame to block re-uploads."""
    try:
        from PIL import Image
    except ImportError:
        return ""
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        frame_path = tmp.name
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "2.0", "-i", video_path, "-vframes", "1", "-q:v", "2", frame_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if not os.path.exists(frame_path) or os.path.getsize(frame_path) < 500:
            return ""
        img = Image.open(frame_path).convert("L").resize((9, 8), Image.Resampling.LANCZOS)
        pixels = list(img.get_flattened_data()) if hasattr(img, "get_flattened_data") else list(img.getdata())
        bits = []
        for row in range(8):
            for col in range(8):
                left = pixels[row * 9 + col]
                right = pixels[row * 9 + col + 1]
                bits.append("1" if left > right else "0")
        return hex(int("".join(bits), 2))[2:].zfill(16)
    except Exception:
        return ""
    finally:
        if os.path.exists(frame_path):
            os.remove(frame_path)


class DeduplicatedHarvester:
    """Harvests YouTube Shorts & Reddit clips while strictly preventing clip repetition."""

    def __init__(self):
        self.used_ids = self._load_json_list(USED_CLIPS_PATH)
        self.used_dhashes = self._load_json_list(USED_DHASHES_PATH)

    @staticmethod
    def _load_json_list(path: Path) -> set:
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return set(json.load(f))
            except Exception:
                return set()
        return set()

    def save_used(self, new_ids: List[str], new_dhashes: List[str]):
        self.used_ids.update(new_ids)
        self.used_dhashes.update([h for h in new_dhashes if h])
        with open(USED_CLIPS_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(self.used_ids), f, indent=2)
        with open(USED_DHASHES_PATH, "w", encoding="utf-8") as f:
            json.dump(sorted(self.used_dhashes), f, indent=2)

    def _find_cookies(self) -> Optional[str]:
        candidates = [
            BASE_DIR / "config" / "cookies.txt",
            BASE_DIR / "cookies.txt",
            BASE_DIR / "www.youtube.com_cookies.txt",
            Path("/content/cookies.txt"),
            Path("/content/www.youtube.com_cookies.txt"),
            Path("/content/drive/MyDrive/cookies.txt"),
            Path("/content/drive/MyDrive/www.youtube.com_cookies.txt"),
            Path("/content/drive/MyDrive/LevelZeroOne_Factory/config/cookies.txt"),
            Path("/content/drive/MyDrive/LevelZeroOne_Factory/cookies.txt"),
            Path("/content/drive/MyDrive/LevelZeroOne_Factory/www.youtube.com_cookies.txt"),
            Path("/kaggle/working/cookies.txt"),
            Path("/kaggle/working/www.youtube.com_cookies.txt"),
        ]
        # Also scan /kaggle/input/*/*cookies.txt if running on Kaggle
        kaggle_input = Path("/kaggle/input")
        if kaggle_input.exists():
            candidates.extend(sorted(kaggle_input.glob("**/*cookies.txt")))
        for p in candidates:
            if p.exists() and p.stat().st_size > 100:
                return str(p)
        return None

    def _harvest_reddit(self, query: str, limit: int = 20) -> List[dict]:
        import urllib.request, urllib.parse
        url = f"https://api.pullpush.io/reddit/search/submission/?q={urllib.parse.quote(query)}&size={limit}&sort=desc"
        req = urllib.request.Request(url, headers={"User-Agent": "LevelZeroOne/1.0"})
        items = []
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for p in data.get("data", []):
                vid_id = f"r_{p.get('id', '')}"
                v_url = str(p.get("url", ""))
                if not p.get("is_video") and "v.redd.it" not in v_url and "streamable.com" not in v_url:
                    continue
                if vid_id in self.used_ids:
                    continue
                items.append({
                    "id": vid_id,
                    "title": p.get("title", ""),
                    "duration": 15,
                    "url": v_url if "v.redd.it" in v_url or "streamable.com" in v_url else f"https://www.reddit.com{p.get('permalink', '')}",
                })
        except Exception as e:
            print(f"[Reddit/Pullpush] Search note for '{query}': {e}")
        return items

    @staticmethod
    def _is_noisy_title(title: str) -> bool:
        tl = title.lower()
        noise = [
            "compilation", "top 10", "top 20", "part ", "news", "speech", "parliament",
            "csgo", "cs:go", "valorant", "minecraft", "roblox", "fortnite", "gta ",
            "podcast", "interview", "trailer", "lyrics", "music video", "unboxing",
            "recipe", "tutorial", "aldi", "haul", "episode", "full movie"
        ]
        return any(w in tl for w in noise)

    def _harvest_dailymotion(self, query: str, limit: int = 12) -> List[dict]:
        import urllib.request, urllib.parse
        url = (
            "https://api.dailymotion.com/videos"
            f"?search={urllib.parse.quote(query)}&language=en&sort=visited&shorter_than=1&limit={limit}"
            "&fields=id,title,duration,url"
        )
        items = []
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for v in data.get("list", []):
                vid_id = f"dm_{v.get('id', '')}"
                dur = v.get("duration") or 0
                title = v.get("title", "")
                if not v.get("id") or vid_id in self.used_ids:
                    continue
                if dur and (dur < 4 or dur > 55):
                    continue
                if self._is_noisy_title(title):
                    continue
                items.append({
                    "id": vid_id,
                    "title": title,
                    "duration": dur,
                    "url": v.get("url"),
                    "source": "dailymotion",
                })
        except Exception as e:
            print(f"[Dailymotion] Search note for '{query}': {e}")
        return items

    def _harvest_bilibili(self, query: str, limit: int = 8) -> List[dict]:
        import urllib.request, urllib.parse
        url = f"https://api.bilibili.com/x/web-interface/search/type?search_type=video&keyword={urllib.parse.quote(query)}"
        items = []
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for v in data.get("data", {}).get("result", [])[:limit]:
                bvid = v.get("bvid")
                if not bvid:
                    continue
                vid_id = f"bili_{bvid}"
                if vid_id in self.used_ids:
                    continue
                title = re.sub(r"<[^>]+>", "", v.get("title", ""))
                items.append({
                    "id": vid_id,
                    "title": title,
                    "duration": 20,
                    "url": f"https://www.bilibili.com/video/{bvid}",
                    "source": "bilibili",
                })
        except Exception as e:
            print(f"[BiliBili] Search note for '{query}': {e}")
        return items

    def _download_with_pytubefix(self, url: str, mp4_path: Path) -> bool:
        try:
            from pytubefix import YouTube
            for client in ["ANDROID_VR", "IOS", "WEB_EMBED"]:
                try:
                    yt = YouTube(url, client=client)
                    stream = yt.streams.filter(progressive=True, file_extension="mp4").order_by("resolution").desc().first()
                    if not stream:
                        stream = yt.streams.filter(file_extension="mp4").order_by("resolution").desc().first()
                    if stream:
                        stream.download(output_path=str(mp4_path.parent), filename=mp4_path.name)
                        if mp4_path.exists() and mp4_path.stat().st_size > 100_000:
                            return True
                except Exception:
                    continue
        except ImportError:
            pass
        return False

    def harvest_category(self, cat_id: str, cat_info: dict, work_dir: Path, max_candidates: int = 14) -> List[dict]:
        work_dir.mkdir(parents=True, exist_ok=True)
        name = cat_info.get("name", cat_id.replace("_", " "))
        harv = cat_info.get("harvester", {})
        primary_q = harv.get("primary_queries", [])
        fallback_q = harv.get("fallback_queries", [])
        raw_queries = primary_q + fallback_q
        if not raw_queries:
            raw_queries = [f"{name} caught on camera shorts", f"{name} fails funny real life"]

        cookies_path = self._find_cookies()
        pot_arg = "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"
        if cookies_path:
            print(f"[Harvest] Using cookies: {cookies_path}")
            yt_auth = ["--cookies", cookies_path, "--extractor-args", f"youtube:player_client=web,mweb;{pot_arg}"]
        else:
            print("[Harvest] No cookies.txt found; prioritizing Dailymotion + BiliBili + Reddit + pytubefix.")
            yt_auth = ["--extractor-args", f"youtube:player_client=mweb,tv;{pot_arg}"]

        seen = set()
        candidates = []

        # 0. Pre-harvested Local/Drive/Kaggle Input Pool (if user uploaded clips)
        pre_dirs = [
            Path(f"/content/drive/MyDrive/LevelZeroOne_Factory/preharvested/{cat_id}"),
            Path(f"/kaggle/input/{cat_id}"),
            Path(f"/kaggle/input/levelzeroone-preharvested/{cat_id}"),
        ]
        for pdir in pre_dirs:
            if pdir.exists():
                for mp4 in sorted(pdir.glob("*.mp4")):
                    vid_id = mp4.stem
                    if vid_id in self.used_ids or vid_id in seen:
                        continue
                    seen.add(vid_id)
                    candidates.append({
                        "id": vid_id,
                        "title": vid_id,
                        "duration": 15,
                        "url": str(mp4),
                        "local_src": str(mp4),
                        "source": "preharvested",
                    })

        # 1. YouTube Search FIRST (yt-dlp flat-playlist + pytubefix Search fallback; highest signal-to-noise!)
        for rq in raw_queries[:4]:
            q = f"ytsearch8:{rq}"
            res = subprocess.run(
                ["yt-dlp", "--js-runtimes", "node", *yt_auth, "--flat-playlist", "--dump-json", q],
                capture_output=True,
                text=True,
            )
            yt_found_this_q = 0
            for line in res.stdout.splitlines():
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                    vid = d.get("id")
                    dur = d.get("duration") or 0
                    title = d.get("title", "")
                    if not vid or vid in self.used_ids or vid in seen:
                        continue
                    if dur and (dur < 4 or dur > 45):
                        continue
                    if self._is_noisy_title(title):
                        continue
                    seen.add(vid)
                    candidates.append({
                        "id": vid,
                        "title": title,
                        "duration": dur,
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "source": "youtube",
                    })
                    yt_found_this_q += 1
                except Exception:
                    pass
            if yt_found_this_q == 0:
                try:
                    from pytubefix import Search
                    for v in Search(rq).videos[:6]:
                        vid = v.video_id
                        dur = v.length or 0
                        title = v.title or ""
                        if not vid or vid in self.used_ids or vid in seen:
                            continue
                        if dur and (dur < 4 or dur > 45):
                            continue
                        if self._is_noisy_title(title):
                            continue
                        seen.add(vid)
                        candidates.append({
                            "id": vid,
                            "title": title,
                            "duration": dur,
                            "url": f"https://www.youtube.com/watch?v={vid}",
                            "source": "youtube",
                        })
                except Exception:
                    pass

        # 2. Pullpush Reddit (clean viral clips, best-effort)
        if len(candidates) < max_candidates:
            clean_rq = raw_queries[0].replace(" shorts", "").replace(" cctv", "")
            for r_item in self._harvest_reddit(clean_rq, limit=10):
                if r_item["id"] not in seen:
                    seen.add(r_item["id"])
                    candidates.append(r_item)

        # 3. Dailymotion LAST-RESORT fallback (only if YouTube + Reddit returned < 8)
        if len(candidates) < 8:
            for rq in raw_queries[:2]:
                clean_rq = rq.replace(" shorts", "").replace(" cctv", "")
                for dm_item in self._harvest_dailymotion(clean_rq, limit=6):
                    if dm_item["id"] not in seen:
                        seen.add(dm_item["id"])
                        candidates.append(dm_item)

        print(f"[Harvest] {cat_id}: {len(candidates)} candidate URLs found across multi-platform fetchers.")
        downloaded = []
        for c in candidates[:max_candidates]:
            vid = c["id"]
            mp4 = work_dir / f"{vid}.mp4"
            sheet = work_dir / f"{vid}_sheet.jpg"
            if not mp4.exists():
                if c.get("local_src") and Path(c["local_src"]).exists():
                    shutil.copy2(c["local_src"], mp4)
                    continue_dl = True
                else:
                    continue_dl = False
                extra = yt_auth if c.get("source") == "youtube" else []
                dl = None if continue_dl else subprocess.run(
                    [
                        "yt-dlp", "--js-runtimes", "node", *extra,
                        "-f", "bestvideo[height<=1920]+bestaudio/best",
                        "--merge-output-format", "mp4",
                        "-o", str(mp4), c["url"],
                    ],
                    capture_output=True,
                    text=True,
                )
                if dl is not None and (dl.returncode != 0 or not mp4.exists()) and c.get("source") == "youtube":
                    if self._download_with_pytubefix(c["url"], mp4):
                        print(f"[pytubefix] Downloaded {vid} via fallback client!")
                    elif dl.stderr.strip():
                        print(f"[Download skip] {vid}: {dl.stderr.strip().splitlines()[-1]}")
                elif dl is not None and dl.returncode != 0 and dl.stderr.strip():
                    print(f"[Download skip] {vid}: {dl.stderr.strip().splitlines()[-1]}")
            if not mp4.exists() or mp4.stat().st_size < 100_000:
                continue
            dhash = compute_video_dhash(str(mp4))
            if dhash and dhash in self.used_dhashes:
                print(f"[Dedup] Skipping perceptual duplicate: {vid} ({dhash})")
                mp4.unlink(missing_ok=True)
                continue
            probe = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1", str(mp4),
                ],
                capture_output=True,
                text=True,
            )
            try:
                dur = max(2.0, float(probe.stdout.strip()))
            except Exception:
                dur = 16.0
            fps_val = 16.0 / dur
            sheet.unlink(missing_ok=True)
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", str(mp4),
                    "-vf", f"fps={fps_val:.5f},scale=320:-1,tile=4x4",
                    "-frames:v", "1", "-q:v", "3", str(sheet),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            valid_sheet = False
            if sheet.exists() and sheet.stat().st_size > 2000:
                try:
                    from PIL import Image
                    with Image.open(sheet) as im:
                        im.verify()
                    valid_sheet = True
                except Exception:
                    sheet.unlink(missing_ok=True)
            if valid_sheet:
                c["mp4_path"] = str(mp4)
                c["sheet_path"] = str(sheet)
                c["dhash"] = dhash
                c["duration"] = dur
                c["tile_step_sec"] = dur / 16.0
                downloaded.append(c)
        return downloaded


def _parse_json_reply(raw: str) -> dict:
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except Exception:
        return {}


class DualVLMCurator:
    """
    Runs VLM #1 and VLM #2 sequentially via local Ollama (http://127.0.0.1:11434/api/chat).
    Uses keep_alive=0 so each model unloads 100% of T4 VRAM before the next stage.
    Never force-accepts rejected clips; enforces strict_visual_requirements and diversity.
    """

    def __init__(
        self,
        vlm1_model: str = "qwen2.5vl:7b",
        vlm2_model: str = "minicpm-v:8b",
        ollama_url: str = "http://127.0.0.1:11434/api/chat",
        **kwargs,
    ):
        self.vlm1_model = vlm1_model
        self.vlm2_model = vlm2_model
        self.ollama_url = ollama_url

    @staticmethod
    def _encode_capped_b64(image_path: str, max_dim: int = 1024) -> str:
        import base64, io
        from PIL import Image
        img = Image.open(image_path).convert("RGB")
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode("utf-8")

    def _ask_ollama(self, model: str, image_path: str, prompt: str, is_last: bool = False) -> dict:
        import urllib.request
        try:
            img_b64 = self._encode_capped_b64(image_path)
        except Exception as e:
            print(f"[Ollama/{model}] Bad contact sheet {image_path}: {e}")
            return {}
        payload = {
            "model": model,
            "stream": False,
            "format": "json",
            "keep_alive": 0 if is_last else "10m",
            "options": {"temperature": 0.1},
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                    "images": [img_b64],
                }
            ],
        }
        req = urllib.request.Request(
            self.ollama_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            content = data.get("message", {}).get("content", "{}")
            return _parse_json_reply(content)
        except Exception as e:
            print(f"[Ollama/{model}] Inference note: {e}")
            return {}

    def curate_and_rank(self, cat_info: dict, candidates: List[dict]) -> List[dict]:
        cat_name = cat_info.get("name", "Viral Moments")
        strict_req = cat_info.get("harvester", {}).get(
            "strict_visual_requirements",
            f"Must clearly show real-world {cat_name} action with a visible payoff."
        )
        few_shot_refs = (
            "REFERENCE EXAMPLES (Learn from these exact editorial decisions):\n"
            "- ACCEPT (score 9): Living room CCTV, toddler tumbles off foam steps, dad throws pillow under head, celebrates -> start_sec=0.0, duration_sec=5.2, impact_sec=2.8, activity_key='pillow_save', punchline='PILLOW SNIPER'.\n"
            "- ACCEPT (score 10): Baseball stadium crowd, dad cradling baby catches foul ball barehanded, crowd erupts -> start_sec=1.2, duration_sec=7.5, impact_sec=3.1, activity_key='stadium_catch', punchline='BAREHAND HERO'.\n"
            "- ACCEPT (score 7): Home cam, child flips over crib rail, dad dives & catches, slow-mo replay follows -> cut BEFORE replay: start_sec=0.0, duration_sec=4.8, impact_sec=2.4, has_black_sidebars=true, activity_key='crib_dive'.\n"
            "- REJECT (accept=false): Person standing still talking to camera or holding a prop with NO action or payoff.\n"
            "- REJECT (accept=false): Politician speaking at a desk, podcast, or news anchor talking head.\n"
            "- REJECT (accept=false): CS:GO / Call of Duty / GTA / Minecraft gaming footage or AI-generated animation.\n"
            "- REJECT (accept=false): Good Morning America / Fox 5 / Inside Edition TV news banners or giant subscribe watermarks.\n"
        )

        # Phase 1: VLM #1 (Primary Curator)
        print(f"[VLM #1: {self.vlm1_model}] Inspecting {len(candidates)} contact sheets...")
        vlm1_accepted = []
        for idx, c in enumerate(candidates):
            is_last = idx == len(candidates) - 1
            dur = float(c.get("duration", 16.0))
            step = float(c.get("tile_step_sec", dur / 16.0))
            prompt = (
                f"You are a top 0.1% YouTube Shorts Curator for category '{cat_name}'.\n"
                f"STRICT VISUAL REQUIREMENT: {strict_req}\n"
                f"{few_shot_refs}"
                f"This 4x4 grid shows 16 sequential frames from ONE continuous {dur:.1f}s video clip "
                f"(tile 1 = 0.0s to tile 16 = {dur:.1f}s, ~{step:.2f}s per tile, left-to-right, top-to-bottom).\n"
                "Analyze carefully:\n"
                "1. REJECT (accept=false) ONLY if: it is gaming/FPS/GTA gameplay, AI animation, a talking head/podcast/news anchor, "
                "a static slideshow/tutorial with no action, TV news tickers, or completely unrelated to the category.\n"
                f"2. ACCEPT (accept=true) if this is genuine real-world footage fitting '{cat_name}' with a visible action, fail, reaction, or payoff anywhere in the 16 frames.\n"
                f"3. Identify the best Cause -> Payoff -> Reaction window within 0.0s..{dur:.1f}s "
                "(start_sec, duration_sec between 4.5 and 8.5, impact_sec relative to start_sec). Cut BEFORE any slow-mo replay.\n"
                "4. Name the specific activity_key in 1-2 words (e.g. 'trampoline', 'ice_rink', 'ladder', 'skateboard') so we never repeat the same activity.\n"
                "5. Set has_black_sidebars=true if black pillarboxes appear on left/right.\n"
                'Return ONLY JSON: {"accept": bool, "reason": str, "activity_key": str, "has_black_sidebars": bool, '
                '"start_sec": float, "duration_sec": float, "impact_sec": float, "score": int, "punchline": str}'
            )
            m1 = self._ask_ollama(self.vlm1_model, c["sheet_path"], prompt, is_last=is_last)
            if m1.get("accept") is True:
                vlm1_accepted.append((c, m1))
                print(f"  [VLM1 ACCEPT] {c['id']} ({m1.get('activity_key', '?')}, score={m1.get('score', '?')})")
            else:
                print(f"  [VLM1 REJECT] {c['id']}: {m1.get('reason', 'off-topic or invalid JSON')}")

        subprocess.run(["ollama", "stop", self.vlm1_model], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if len(vlm1_accepted) < 5:
            print(f"[Curator] Only {len(vlm1_accepted)} clips passed VLM #1 (need 5). Refusing garbage fallback.")
            return []

        # Phase 2: VLM #2 (Senior Verifier & Ranker)
        print(f"[VLM #2: {self.vlm2_model}] Verifying & ranking {len(vlm1_accepted)} shortlisted clips...")
        scored = []
        for idx, (c, m1) in enumerate(vlm1_accepted):
            is_last = idx == len(vlm1_accepted) - 1
            dur = float(c.get("duration", 16.0))
            step = float(c.get("tile_step_sec", dur / 16.0))
            prompt = (
                f"You are the Senior Video Ranker for '{cat_name}'.\n"
                f"STRICT REQUIREMENT: {strict_req}\n"
                f"{few_shot_refs}"
                f"Verify this 4x4 sequential contact sheet ({dur:.1f}s total, ~{step:.2f}s per tile):\n"
                "1. Is it real-world footage matching the category (NOT gaming, NOT talking head, NOT TV news)?\n"
                "2. Does it show a clear Cause -> Payoff -> Reaction moment?\n"
                "3. Score virality, stakes, and visual clarity from 1 to 10.\n"
                'Return ONLY JSON: {"verified": bool, "rank_score": int, "why": str}'
            )
            m2 = self._ask_ollama(self.vlm2_model, c["sheet_path"], prompt, is_last=is_last)
            if m2.get("verified") is not True:
                print(f"  [VLM2 REJECT] {c['id']}: {m2.get('why', 'failed verification')}")
                continue
            total_score = float(m1.get("score", 5)) + float(m2.get("rank_score", 5))
            clip_dur = min(8.5, max(4.5, float(m1.get("duration_sec", 5.8))))
            clip_dur = min(clip_dur, dur)
            start_sec = max(0.0, min(float(m1.get("start_sec", 0.0)), max(0.0, dur - clip_dur)))
            impact_sec = min(max(0.8, float(m1.get("impact_sec", clip_dur * 0.5))), max(0.8, clip_dur - 0.5))
            scored.append({
                **c,
                "activity_key": str(m1.get("activity_key", "general")).lower().strip(),
                "has_black_sidebars": bool(m1.get("has_black_sidebars", False)),
                "start_sec": start_sec,
                "duration_sec": clip_dur,
                "impact_sec": impact_sec,
                "punchline": str(m1.get("punchline", "INSANE MOMENT")).upper()[:22],
                "total_score": total_score,
            })

        subprocess.run(["ollama", "stop", self.vlm2_model], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if len(scored) < 5:
            print(f"[Curator] Only {len(scored)} clips passed BOTH VLMs (need 5).")
            return []

        # Enforce visual diversity: max 1 clip per activity_key first, then fill if needed
        scored.sort(key=lambda x: x["total_score"], reverse=True)
        diverse = []
        used_activities = set()
        for item in scored:
            act = item["activity_key"]
            if act not in used_activities:
                diverse.append(item)
                used_activities.add(act)
            if len(diverse) == 5:
                break
        if len(diverse) < 5:
            for item in scored:
                if item not in diverse:
                    diverse.append(item)
                if len(diverse) == 5:
                    break

        # Sort ascending: index 0 = Rank 5 (opener) ... index 4 = Rank 1 (longest Grandmaster climax)
        diverse.sort(key=lambda x: x["total_score"])
        diverse[4]["duration_sec"] = max(7.5, diverse[4]["duration_sec"])
        return diverse


class GPURenderAndMaster:
    """Trims via NVENC (with libx264 fallback), renders Remotion RankingShort, and runs EBU R128 QA."""

    @staticmethod
    def _has_nvenc() -> bool:
        res = subprocess.run(["ffmpeg", "-encoders"], capture_output=True, text=True)
        return "h264_nvenc" in res.stdout

    def normalize_and_build_cuesheet(
        self, cat_id: str, cat_info: dict, top5: List[dict], stem_rel: str, work_dir: Path
    ) -> Path:
        clips_dir = BASE_DIR / "public" / "clips" / f"colab_{cat_id}"
        clips_dir.mkdir(parents=True, exist_ok=True)
        use_nvenc = self._has_nvenc()
        nvenc_codec = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "19"]
        x264_codec = ["-c:v", "libx264", "-preset", "fast", "-crf", "18"]

        cue_clips = []
        audio_hook = cat_info.get("audio_hook", {})
        hook_stem = audio_hook.get("stem", "")
        if hook_stem.startswith("public/"):
            hook_stem = hook_stem[len("public/"):]
        has_valid_hook = bool(hook_stem and (BASE_DIR / "public" / hook_stem).exists())

        for idx, item in enumerate(top5):
            rank = 5 - idx
            dst = clips_dir / f"clip_{rank}.mp4"
            vf = "crop=ih*9/16:ih:(iw-ih*9/16)/2:0,scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=30" if item.get("has_black_sidebars") else "scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=30"
            base_in = [
                "ffmpeg", "-y",
                "-ss", str(item["start_sec"]),
                "-i", item["mp4_path"],
                "-t", str(item["duration_sec"]),
                "-vf", vf,
            ]
            tail_out = ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", str(dst)]
            codec = nvenc_codec if use_nvenc else x264_codec
            res = subprocess.run([*base_in, *codec, *tail_out], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if res.returncode != 0 and use_nvenc:
                subprocess.run([*base_in, *x264_codec, *tail_out], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            elif res.returncode != 0:
                raise subprocess.CalledProcessError(res.returncode, [*base_in, *codec, *tail_out])
            dur_frames = int(round(item["duration_sec"] * 30))
            impact_frame = min(dur_frames - 15, max(15, int(round(item["impact_sec"] * 30))))

            clip_entry = {
                "videoPath": f"clips/colab_{cat_id}/clip_{rank}.mp4",
                "durationInFrames": dur_frames,
                "impactFrameOffset": impact_frame,
                "punchlineText": item["punchline"],
            }
            if has_valid_hook and audio_hook.get("trigger_timing") == "at_climax_freeze":
                freeze_jpg = clips_dir / f"freeze_{rank}.jpg"
                freeze_sec = round(impact_frame / 30.0, 3)
                subprocess.run(
                    ["ffmpeg", "-y", "-ss", str(freeze_sec), "-i", str(dst), "-vframes", "1", "-q:v", "2", str(freeze_jpg)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                if freeze_jpg.exists():
                    clip_entry["freezeImagePath"] = f"clips/colab_{cat_id}/freeze_{rank}.jpg"
                    clip_entry["freezeFrameOffset"] = impact_frame
                    clip_entry["freezeDurationFrames"] = int(audio_hook.get("freeze_frames", 36))
                    clip_entry["audioHookPath"] = hook_stem
            cue_clips.append(clip_entry)

        cue_path = work_dir / f"cue_sheet_{cat_id}.json"
        cue_data = {
            "titleHeader": cat_info.get("title_header", "Ranking Best Of"),
            "subjectHeader": cat_info.get("subject_header", cat_info.get("name", cat_id.replace("_", " ").title())),
            "versionTag": cat_info.get("version_tag", "(Viral Edition)"),
            "subCategoryId": cat_id,
            "subCategoryName": cat_info.get("name", cat_id).upper(),
            "niche": cat_info.get("niche", "human_fails"),
            "globalAudioPath": stem_rel,
            "showSubtitles": False,
            "enableLogoPopupDemo": False,
            "clips": cue_clips,
        }
        cue_path.write_text(json.dumps(cue_data, indent=2), encoding="utf-8")
        return cue_path

    def render_and_master(self, cat_id: str, cue_path: Path, out_dir: Path) -> dict:
        sys.path.insert(0, str(BASE_DIR))
        from unified_master_and_qa import unified_master_and_qa

        out_dir.mkdir(parents=True, exist_ok=True)
        raw_mp4 = out_dir / f"{cat_id}_raw.mp4"
        mastered_mp4 = out_dir / f"{cat_id}_mastered.mp4"
        qa_sheet = out_dir / f"{cat_id}_qa_sheet.jpg"

        npx_bin = "npx.cmd" if sys.platform == "win32" else "npx"
        remotion_conc = max(1, min(4, os.cpu_count() or 2))
        subprocess.run(
            [
                npx_bin, "remotion", "render",
                "src/remotion/index.ts", "RankingShort",
                str(raw_mp4),
                f"--props={cue_path}",
                "--gl=angle",
                f"--concurrency={remotion_conc}",
                "--log=warn",
            ],
            cwd=str(BASE_DIR),
            check=True,
        )
        qa_res = unified_master_and_qa(str(raw_mp4), str(mastered_mp4), str(qa_sheet))
        raw_mp4.unlink(missing_ok=True)
        shutil.rmtree(BASE_DIR / "public" / "clips" / f"colab_{cat_id}", ignore_errors=True)
        return qa_res


def run_batch(
    batch_size: int = 5,
    start_category: Optional[str] = None,
    vlm1_model: str = "qwen2.5vl:7b",
    vlm2_model: str = "minicpm-v:8b",
    clear_hf_cache: bool = False,
    github_sync: bool = True,
    out_dir: str = str(BASE_DIR / "output" / "colab_factory"),
):
    sync = GitHubMemorySync(enabled=github_sync)
    sync.pull()

    tracker = CategoryTracker()
    harvester = DeduplicatedHarvester()
    curator = DualVLMCurator(vlm1_model=vlm1_model, vlm2_model=vlm2_model)
    renderer = GPURenderAndMaster()

    queue = tracker.get_queue(start_category=start_category, batch_size=batch_size)
    print(f"[Batch] Processing {len(queue)} categories: {queue}")

    for cat_id in queue:
        cat_info = tracker.subcategories[cat_id]
        work_dir = BASE_DIR / "temp_harvest" / f"colab_{cat_id}"
        try:
            candidates = harvester.harvest_category(cat_id, cat_info, work_dir, max_candidates=20)
            if len(candidates) < 5:
                print(f"[Skip] {cat_id}: fewer than 5 unique candidates found.")
                continue
            top5 = curator.curate_and_rank(cat_info, candidates)
            if len(top5) < 5:
                print(f"[Skip] {cat_id}: VLM quality gate rejected off-topic clips (<5 clean clips).")
                continue
            stem_rel = tracker.resolve_stem(cat_id)
            cue_path = renderer.normalize_and_build_cuesheet(cat_id, cat_info, top5, stem_rel, work_dir)
            qa_res = renderer.render_and_master(cat_id, cue_path, Path(out_dir))

            if qa_res.get("status") == "PASS":
                try:
                    sys.path.insert(0, str(BASE_DIR))
                    from scripts.multiplatform_metadata_engine import generate_multiplatform_packet
                    packet = generate_multiplatform_packet(
                        sub_category_id=cat_id,
                        display_name=cat_info.get("name", cat_id.replace("_", " ").title()),
                        niche=cat_info.get("niche", "human_fails"),
                        video_path=qa_res.get("mastered_file", ""),
                        ranks_summary=[x.get("punchline", "Viral Moment").title() for x in top5],
                    )
                    meta_path = Path(out_dir) / f"{cat_id}_metadata.json"
                    meta_path.write_text(json.dumps(packet, indent=2), encoding="utf-8")
                except Exception as me:
                    print(f"[Metadata note] {me}")

                harvester.save_used([x["id"] for x in top5], [x.get("dhash", "") for x in top5])
                tracker.mark_completed(cat_id)
                sync.push_memory(cat_id)
                print(f"[SUCCESS] {cat_id} mastered + metadata exported & synced!")
            else:
                print(f"[QA FAIL] {cat_id}: {qa_res}")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


def run_self_test() -> int:
    tracker = CategoryTracker()
    total = len(tracker.subcategories)
    missing = []
    for cid in tracker.subcategories:
        stem = tracker.resolve_stem(cid)
        if not (BASE_DIR / "public" / stem).exists():
            missing.append((cid, stem))
    harvester = DeduplicatedHarvester()
    print(f"[SelfTest] Total categories: {total} | Missing stems: {len(missing)} | Used clips: {len(harvester.used_ids)}")
    assert total == 61, f"Expected 61 categories, got {total}"
    assert len(missing) == 0, f"Missing stems: {missing}"
    print("[SelfTest] PASS")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Colab 61-Category Automated Pipeline Runner")
    parser.add_argument("--self-test", action="store_true", help="Verify all 61 categories and stems resolve cleanly")
    parser.add_argument("--batch-size", type=int, default=5)
    parser.add_argument("--start-category", type=str, default=None)
    parser.add_argument("--vlm1", type=str, default="qwen2.5vl:7b")
    parser.add_argument("--vlm2", type=str, default="minicpm-v:8b")
    parser.add_argument("--no-clear-hf", action="store_true")
    parser.add_argument("--no-github-sync", action="store_true")
    parser.add_argument("--out-dir", type=str, default=str(BASE_DIR / "output" / "colab_factory"))
    args = parser.parse_args()
    if args.self_test:
        sys.exit(run_self_test())
    run_batch(
        batch_size=args.batch_size,
        start_category=args.start_category,
        vlm1_model=args.vlm1,
        vlm2_model=args.vlm2,
        clear_hf_cache=not args.no_clear_hf,
        github_sync=not args.no_github_sync,
        out_dir=args.out_dir,
    )
