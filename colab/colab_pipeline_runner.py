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
            BASE_DIR / "cookies.txt",
            BASE_DIR / "www.youtube.com_cookies.txt",
            Path("/content/cookies.txt"),
            Path("/content/www.youtube.com_cookies.txt"),
            Path("/content/drive/MyDrive/cookies.txt"),
            Path("/content/drive/MyDrive/www.youtube.com_cookies.txt"),
            Path("/content/drive/MyDrive/LevelZeroOne_Factory/cookies.txt"),
            Path("/content/drive/MyDrive/LevelZeroOne_Factory/www.youtube.com_cookies.txt"),
        ]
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

    def _harvest_dailymotion(self, query: str, limit: int = 10) -> List[dict]:
        import urllib.request, urllib.parse
        url = (
            "https://api.dailymotion.com/videos"
            f"?search={urllib.parse.quote(query)}&shorter_than=1&limit={limit}"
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
                if any(w in title.lower() for w in ["compilation", "top 10", "top 20", "part "]):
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

        # 1. Dailymotion Official API (zero bot-block on Colab IPs!)
        for rq in raw_queries[:3]:
            clean_rq = rq.replace(" shorts", "").replace(" cctv", "")
            for dm_item in self._harvest_dailymotion(clean_rq, limit=8):
                if dm_item["id"] not in seen:
                    seen.add(dm_item["id"])
                    candidates.append(dm_item)

        # 2. BiliBili Search API (zero bot-block on Colab IPs!)
        if len(candidates) < max_candidates:
            for b_item in self._harvest_bilibili(name, limit=6):
                if b_item["id"] not in seen:
                    seen.add(b_item["id"])
                    candidates.append(b_item)

        # 3. Pullpush Reddit (best-effort)
        if len(candidates) < max_candidates:
            clean_rq = raw_queries[0].replace(" shorts", "").replace(" cctv", "")
            for r_item in self._harvest_reddit(clean_rq, limit=10):
                if r_item["id"] not in seen:
                    seen.add(r_item["id"])
                    candidates.append(r_item)

        # 4. YouTube search (uses cookies/PO-token or pytubefix fallback)
        if len(candidates) < max_candidates:
            for rq in raw_queries[:3]:
                q = f"ytsearch6:{rq}"
                res = subprocess.run(
                    ["yt-dlp", "--js-runtimes", "node", *yt_auth, "--flat-playlist", "--dump-json", q],
                    capture_output=True,
                    text=True,
                )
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
                        if dur and (dur < 5 or dur > 45):
                            continue
                        if any(w in title.lower() for w in ["compilation", "top 10", "top 20", "part "]):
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

        print(f"[Harvest] {cat_id}: {len(candidates)} candidate URLs found across multi-platform fetchers.")
        downloaded = []
        for c in candidates[:max_candidates]:
            vid = c["id"]
            mp4 = work_dir / f"{vid}.mp4"
            sheet = work_dir / f"{vid}_sheet.jpg"
            if not mp4.exists():
                extra = yt_auth if c.get("source") == "youtube" else []
                dl = subprocess.run(
                    [
                        "yt-dlp", "--js-runtimes", "node", *extra,
                        "-f", "bestvideo[height<=1920]+bestaudio/best",
                        "--merge-output-format", "mp4",
                        "-o", str(mp4), c["url"],
                    ],
                    capture_output=True,
                    text=True,
                )
                if (dl.returncode != 0 or not mp4.exists()) and c.get("source") == "youtube":
                    if self._download_with_pytubefix(c["url"], mp4):
                        print(f"[pytubefix] Downloaded {vid} via fallback client!")
                    elif dl.stderr.strip():
                        print(f"[Download skip] {vid}: {dl.stderr.strip().splitlines()[-1]}")
                elif dl.returncode != 0 and dl.stderr.strip():
                    print(f"[Download skip] {vid}: {dl.stderr.strip().splitlines()[-1]}")
            if not mp4.exists() or mp4.stat().st_size < 100_000:
                continue
            dhash = compute_video_dhash(str(mp4))
            if dhash and dhash in self.used_dhashes:
                print(f"[Dedup] Skipping perceptual duplicate: {vid} ({dhash})")
                mp4.unlink(missing_ok=True)
                continue
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(mp4), "-vf", "fps=2,scale=260:-1,tile=6x6", "-frames:v", "1", "-q:v", "3", str(sheet)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if sheet.exists():
                c["mp4_path"] = str(mp4)
                c["sheet_path"] = str(sheet)
                c["dhash"] = dhash
                downloaded.append(c)
        return downloaded


# Subprocess worker script for isolated Dual-VLM inference (guarantees 100% VRAM release on exit)
_VLM_WORKER_CODE = r'''
import os, json, sys, gc, torch
os.environ["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"
from PIL import Image
from transformers import AutoProcessor, BitsAndBytesConfig

mode = sys.argv[1]       # "vlm1" or "vlm2"
model_id = sys.argv[2]
payload_path = sys.argv[3]
out_path = sys.argv[4]

with open(payload_path, "r", encoding="utf-8") as f:
    payload = json.load(f)

bnb_config = BitsAndBytesConfig(
    load_in_4bit=True,
    bnb_4bit_compute_dtype=torch.float16,
    bnb_4bit_quant_type="nf4",
)

def load_capped_image(path, max_dim=1024):
    img = Image.open(path).convert("RGB")
    img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    return img

results = []
if mode == "vlm1":
    from transformers import Qwen2_5_VLForConditionalGeneration
    processor = AutoProcessor.from_pretrained(
        model_id,
        min_pixels=256 * 28 * 28,
        max_pixels=768 * 28 * 28,
        trust_remote_code=True,
    )
    model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
        model_id, quantization_config=bnb_config, device_map="auto", trust_remote_code=True
    ).eval()
    for item in payload["candidates"]:
        img = load_capped_image(item["sheet_path"], max_dim=1024)
        prompt = (
            f"You are a top 0.1% YouTube Shorts Curator for '{payload['category_name']}'. "
            "This 6x6 contact sheet is sampled at 2fps (each tile = 0.5 seconds, left-to-right, top-to-bottom). "
            "Inspect carefully like a human editor:\n"
            "1. REJECT (accept=false) if there are TV news tickers (GMA/Fox/Inside Edition), big subscribe watermarks, gaming footage, or AI animation.\n"
            "2. Identify the exact Cause -> Payoff (Apex) -> Reaction arc. If a slow-mo replay starts after the reaction, set duration_sec BEFORE the replay.\n"
            "3. Check if the vertical video has black pillarboxes on the left/right sides (has_black_sidebars=true).\n"
            "4. Name the scene_setting in 1-2 words (e.g. living_room, stadium, roadway, forest, kitchen, gym) so we enforce visual diversity.\n"
            "Reply ONLY with strict JSON:\n"
            '{"accept": true/false, "reason": "...", "scene_setting": "...", "has_black_sidebars": true/false, '
            '"start_sec": 0.0, "duration_sec": 6.0, "impact_sec": 3.0, "score": 1-10, "punchline": "2 WORD HOOK"}'
        )
        messages = [{"role": "user", "content": [{"type": "image", "image": img}, {"type": "text", "text": prompt}]}]
        text = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = processor(text=[text], images=[img], padding=True, return_tensors="pt").to(model.device)
        with torch.inference_mode():
            out_ids = model.generate(**inputs, max_new_tokens=220)
        reply = processor.batch_decode(out_ids[:, inputs.input_ids.shape[1]:], skip_special_tokens=True)[0]
        del inputs, out_ids
        torch.cuda.empty_cache()
        results.append({"id": item["id"], "raw": reply})
else:
    if "qwen2-vl" in model_id.lower():
        from transformers import Qwen2VLForConditionalGeneration
        processor = AutoProcessor.from_pretrained(
            model_id, min_pixels=256 * 28 * 28, max_pixels=768 * 28 * 28, trust_remote_code=True
        )
        model = Qwen2VLForConditionalGeneration.from_pretrained(
            model_id, quantization_config=bnb_config, device_map="auto", trust_remote_code=True
        ).eval()
        for item in payload["candidates"]:
            img = load_capped_image(item["sheet_path"], max_dim=1024)
            prompt = (
                f"You are the Senior Video Ranker for '{payload['category_name']}'. "
                "Inspect this 2fps (0.5s/tile) contact sheet and verify:\n"
                "1. Zero TV news graphics, zero heavy watermarks, 100% real-world footage.\n"
                "2. Complete Cause -> Payoff -> Reaction story arc.\n"
                "3. Score virality, stakes, and visual clarity from 1 to 10 (10 = Grandmaster Rank #1 finale).\n"
                'Reply ONLY with strict JSON: {"verified": true/false, "rank_score": 1-10, "why": "..."}'
            )
            messages = [{"role": "user", "content": [{"type": "image", "image": img}, {"type": "text", "text": prompt}]}]
            text = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = processor(text=[text], images=[img], padding=True, return_tensors="pt").to(model.device)
            with torch.inference_mode():
                out_ids = model.generate(**inputs, max_new_tokens=160)
            reply = processor.batch_decode(out_ids[:, inputs.input_ids.shape[1]:], skip_special_tokens=True)[0]
            del inputs, out_ids
            torch.cuda.empty_cache()
            results.append({"id": item["id"], "raw": reply})
    else:
        from transformers import AutoModel, AutoTokenizer
        model = AutoModel.from_pretrained(
            model_id, quantization_config=bnb_config, device_map="auto", trust_remote_code=True
        ).eval()
        tokenizer = AutoTokenizer.from_pretrained(model_id, trust_remote_code=True)
        for item in payload["candidates"]:
            img = load_capped_image(item["sheet_path"], max_dim=1024)
            prompt = (
                f"You are the Senior Video Ranker for '{payload['category_name']}'. "
                "Inspect this 2fps (0.5s/tile) contact sheet and verify:\n"
                "1. Zero TV news graphics, zero heavy watermarks, 100% real-world footage.\n"
                "2. Complete Cause -> Payoff -> Reaction story arc.\n"
                "3. Score virality, stakes, and visual clarity from 1 to 10 (10 = Grandmaster Rank #1 finale).\n"
                'Reply ONLY with strict JSON: {"verified": true/false, "rank_score": 1-10, "why": "..."}'
            )
            msgs = [{"role": "user", "content": [img, prompt]}]
            with torch.inference_mode():
                reply = model.chat(image=None, msgs=msgs, tokenizer=tokenizer)
            torch.cuda.empty_cache()
            results.append({"id": item["id"], "raw": reply})

with open(out_path, "w", encoding="utf-8") as f:
    json.dump(results, f, indent=2)

del model
gc.collect()
torch.cuda.empty_cache()
'''


def _parse_json_reply(raw: str) -> dict:
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except Exception:
        return {}


class DualVLMCurator:
    """Runs VLM #1 and VLM #2 sequentially in isolated subprocesses to protect GPU VRAM."""

    def __init__(
        self,
        vlm1_model: str = "Qwen/Qwen2.5-VL-7B-Instruct",
        vlm2_model: str = "Qwen/Qwen2-VL-7B-Instruct",
        clear_hf_cache: bool = True,
    ):
        self.vlm1_model = vlm1_model
        self.vlm2_model = vlm2_model
        self.clear_hf_cache = clear_hf_cache

    def _run_vlm_subprocess(self, mode: str, model_id: str, payload: dict, work_dir: Path) -> List[dict]:
        worker_py = work_dir / f"_worker_{mode}.py"
        payload_json = work_dir / f"_payload_{mode}.json"
        out_json = work_dir / f"_out_{mode}.json"
        worker_py.write_text(_VLM_WORKER_CODE, encoding="utf-8")
        payload_json.write_text(json.dumps(payload), encoding="utf-8")

        subprocess.run(
            [sys.executable, str(worker_py), mode, model_id, str(payload_json), str(out_json)],
            check=True,
        )
        return json.loads(out_json.read_text(encoding="utf-8"))

    def curate_and_rank(self, cat_name: str, candidates: List[dict], work_dir: Path) -> List[dict]:
        payload = {"category_name": cat_name, "candidates": candidates}
        vlm1_out = {r["id"]: _parse_json_reply(r["raw"]) for r in self._run_vlm_subprocess("vlm1", self.vlm1_model, payload, work_dir)}

        accepted = [c for c in candidates if vlm1_out.get(c["id"], {}).get("accept", True)]
        if len(accepted) < 5:
            accepted = candidates[:7]

        vlm2_out = {r["id"]: _parse_json_reply(r["raw"]) for r in self._run_vlm_subprocess("vlm2", self.vlm2_model, {"category_name": cat_name, "candidates": accepted}, work_dir)}

        if self.clear_hf_cache:
            hf_cache = Path.home() / ".cache" / "huggingface" / "hub"
            if hf_cache.exists():
                shutil.rmtree(hf_cache, ignore_errors=True)
                print("[VRAM/Disk] Cleared HuggingFace cache before video rendering.")

        scored = []
        for c in accepted:
            m1 = vlm1_out.get(c["id"], {})
            m2 = vlm2_out.get(c["id"], {})
            if m2.get("verified") is False and len(accepted) > 5:
                continue
            total_score = float(m1.get("score", 6)) + float(m2.get("rank_score", 6))
            scored.append({
                **c,
                "scene_setting": str(m1.get("scene_setting", "general")).lower().strip(),
                "has_black_sidebars": bool(m1.get("has_black_sidebars", False)),
                "start_sec": float(m1.get("start_sec", 0.0)),
                "duration_sec": min(8.5, max(4.5, float(m1.get("duration_sec", 6.0)))),
                "impact_sec": float(m1.get("impact_sec", 3.0)),
                "punchline": str(m1.get("punchline", "INSANE MOMENT")).upper()[:22],
                "total_score": total_score,
            })

        # Enforce visual diversity: max 2 clips per scene_setting when enough candidates exist
        scored.sort(key=lambda x: x["total_score"], reverse=True)
        diverse = []
        setting_counts: Dict[str, int] = {}
        for item in scored:
            s = item["scene_setting"]
            if setting_counts.get(s, 0) < 2:
                diverse.append(item)
                setting_counts[s] = setting_counts.get(s, 0) + 1
            if len(diverse) == 5:
                break
        if len(diverse) < 5:
            for item in scored:
                if item not in diverse:
                    diverse.append(item)
                if len(diverse) == 5:
                    break

        # Sort ascending so index 0 = Rank 5 (lowest) ... index 4 = Rank 1 (highest, longest)
        diverse.sort(key=lambda x: x["total_score"])
        if len(diverse) == 5:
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
        v_codec = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "19"] if self._has_nvenc() else ["-c:v", "libx264", "-preset", "fast", "-crf", "18"]

        cue_clips = []
        for idx, item in enumerate(top5):
            rank = 5 - idx
            dst = clips_dir / f"clip_{rank}.mp4"
            vf = "crop=ih*9/16:ih:(iw-ih*9/16)/2:0,fps=30" if item.get("has_black_sidebars") else "fps=30"
            cmd = [
                "ffmpeg", "-y",
                "-ss", str(item["start_sec"]),
                "-i", item["mp4_path"],
                "-t", str(item["duration_sec"]),
                "-vf", vf,
                *v_codec, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                str(dst),
            ]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            dur_frames = int(round(item["duration_sec"] * 30))
            impact_frame = min(dur_frames - 10, max(15, int(round(item["impact_sec"] * 30))))
            cue_clips.append({
                "videoPath": f"clips/colab_{cat_id}/clip_{rank}.mp4",
                "durationInFrames": dur_frames,
                "impactFrameOffset": impact_frame,
                "punchlineText": item["punchline"],
            })

        cue_path = work_dir / f"cue_sheet_{cat_id}.json"
        cue_data = {
            "titleHeader": "Ranking Best Of",
            "subjectHeader": cat_info.get("name", cat_id.replace("_", " ").title()),
            "versionTag": "(Viral Edition)",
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
        subprocess.run(
            [
                npx_bin, "remotion", "render",
                "src/remotion/index.ts", "RankingShort",
                str(raw_mp4),
                f"--props={cue_path}",
                "--gl=angle",
                "--concurrency=2",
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
    vlm1_model: str = "Qwen/Qwen2.5-VL-7B-Instruct",
    vlm2_model: str = "Qwen/Qwen2-VL-7B-Instruct",
    clear_hf_cache: bool = True,
    github_sync: bool = True,
    out_dir: str = str(BASE_DIR / "output" / "colab_factory"),
):
    sync = GitHubMemorySync(enabled=github_sync)
    sync.pull()

    tracker = CategoryTracker()
    harvester = DeduplicatedHarvester()
    curator = DualVLMCurator(vlm1_model=vlm1_model, vlm2_model=vlm2_model, clear_hf_cache=clear_hf_cache)
    renderer = GPURenderAndMaster()

    queue = tracker.get_queue(start_category=start_category, batch_size=batch_size)
    print(f"[Batch] Processing {len(queue)} categories: {queue}")

    for cat_id in queue:
        cat_info = tracker.subcategories[cat_id]
        work_dir = BASE_DIR / "temp_harvest" / f"colab_{cat_id}"
        try:
            candidates = harvester.harvest_category(cat_id, cat_info, work_dir)
            if len(candidates) < 5:
                print(f"[Skip] {cat_id}: fewer than 5 unique candidates found.")
                continue
            top5 = curator.curate_and_rank(cat_info.get("name", cat_id), candidates, work_dir)
            stem_rel = tracker.resolve_stem(cat_id)
            cue_path = renderer.normalize_and_build_cuesheet(cat_id, cat_info, top5, stem_rel, work_dir)
            qa_res = renderer.render_and_master(cat_id, cue_path, Path(out_dir))

            if qa_res.get("status") == "PASS":
                harvester.save_used([x["id"] for x in top5], [x.get("dhash", "") for x in top5])
                tracker.mark_completed(cat_id)
                sync.push_memory(cat_id)
                print(f"[SUCCESS] {cat_id} mastered & synced to GitHub!")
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
    parser.add_argument("--vlm1", type=str, default="Qwen/Qwen2.5-VL-7B-Instruct")
    parser.add_argument("--vlm2", type=str, default="Qwen/Qwen2-VL-7B-Instruct")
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
