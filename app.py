#!/usr/bin/env python3
"""ComfyPromptStudio — dán prompt, chọn style, ra hình. Không cần mở canvas ComfyUI."""
from __future__ import annotations

import base64
import html
import json
import mimetypes
import os
import random
import re
import shutil
import subprocess
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import tempfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
# ComfyUI folder: env COMFYUI_DIR, else a sibling folder named ComfyUI.
COMFY_DIR = Path(os.environ.get("COMFYUI_DIR") or (ROOT.parent / "ComfyUI"))
STATIC = ROOT / "static"
OUT_DIR = ROOT / "output"
CLIPS_DIR = OUT_DIR / "clips"
CONFIG_PATH = ROOT / "config.json"
STYLES_PATH = ROOT / "styles.json"
CHARS_PATH = ROOT / "characters.json"
SCENES_PATH = ROOT / "scenes.json"
PROJECTS_DIR = ROOT / "projects"
RECIPES_PATH = ROOT / "recipes.json"
QWEN_REFS_DIR = ROOT / "refs" / "qwen_refs"
QWEN_REF_MAX = 10
CODEX_CLI = Path(os.environ.get("APPDATA", str(Path.home() / "AppData/Roaming"))) / "npm" / "codex.cmd"
CODEX_JS = CODEX_CLI.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
NODE_EXE = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs" / "node.exe"
GROK_EXE = Path.home() / ".grok" / "bin" / "grok.exe"


def codex_command(*args: str) -> list[str]:
    if CODEX_JS.exists() and NODE_EXE.exists():
        return [str(NODE_EXE), str(CODEX_JS), *args]
    return [str(CODEX_CLI if CODEX_CLI.exists() else "codex"), *args]

OUT_DIR.mkdir(exist_ok=True)
CLIPS_DIR.mkdir(exist_ok=True)
PROJECTS_DIR.mkdir(exist_ok=True)


def load_list(path: Path) -> list:
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, list) else []
    except (OSError, ValueError):
        return []


def save_list(path: Path, value: list) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def project_items() -> list[dict]:
    items = []
    for path in sorted(PROJECTS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            item = load_json(path)
            item["id"] = path.stem
            items.append(item)
        except (OSError, ValueError):
            continue
    return items


def run_gpt_oauth(prompt: str) -> str:
    """Dùng phiên ChatGPT OAuth đã đăng nhập trong Codex CLI, không cần API key."""
    command = codex_command("exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(ROOT), prompt)
    result = subprocess.run(
        command, cwd=str(ROOT), stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "GPT OAuth lỗi").strip()[-1800:])
    lines = []
    for raw in result.stdout.splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        text = ""
        if isinstance(item, dict):
            text = item.get("text") or item.get("content") or ""
            if isinstance(text, list):
                text = " ".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in text)
            if item.get("type") not in ("agent_message", "message", "output_text"):
                text = ""
        if not text and event.get("type") in ("output_text", "agent_message"):
            text = event.get("text") or event.get("content") or ""
        if text:
            lines.append(str(text))
    output = "\n".join(lines).strip() or result.stdout.strip()
    if not output:
        raise RuntimeError("GPT OAuth trả về rỗng")
    return output

# Creative batch: mỗi ảnh giữ cùng nhân vật/style nhưng đổi ngôn ngữ máy ảnh,
# bố cục và pose để phát triển thành một bộ ảnh thay vì lặp lại cùng một shot.
CREATIVE_FACE_VARIATIONS = [
    "natural candid expression, relaxed eyelids, soft asymmetric smile, subtle head tilt",
    "warm playful expression, eyes looking slightly aside, lips gently parted, natural facial asymmetry",
    "quiet intimate expression, half-lidded warm brown eyes, small genuine smile, relaxed jaw",
    "bright spontaneous smile, lively eyes, tiny cheek lift, candid human expression",
    "thoughtful soft expression, direct warm gaze, lips relaxed, subtle micro-expression",
    "confident warm expression, gentle eyebrow lift, calm eye contact, natural face variation",
]

CREATIVE_CAMERA_VARIATIONS = [
    "NEW CAMERA ANGLE, clearly different viewpoint: medium portrait from eye level, 85mm lens, direct eye contact, balanced composition",
    "NEW CAMERA ANGLE, clearly rotate viewpoint: three-quarter view from the left, camera slightly above eye level, 50mm lens, shoulder turn, rule of thirds",
    "NEW CAMERA ANGLE, clearly different viewpoint: true side profile, side lighting, 85mm lens, negative space in front of the face, editorial composition",
    "NEW CAMERA ANGLE, clearly different viewpoint: full-body shot from a low angle, 35mm lens, confident stance, leading lines",
    "NEW CAMERA ANGLE, clearly different viewpoint: over-the-shoulder shot from behind, 50mm lens, subject looking back, layered cinematic depth",
    "NEW CAMERA ANGLE, clearly different viewpoint: wide environmental portrait from farther away, 35mm lens, subject off-center, rich background context",
    "NEW CAMERA ANGLE, clearly different viewpoint: close-up beauty shot, 105mm lens, subtle head tilt, soft bokeh, detailed expression",
    "NEW CAMERA ANGLE, clearly different viewpoint: seated candid three-quarter angle, camera off-axis, 50mm lens, natural gesture, documentary framing",
]


class FIFOAIQueue:
    """Một hàng đợi FIFO cho các tác vụ dùng GPU, tránh Ollama/Comfy chạy chồng."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.next_ticket = 0
        self.serving = 0
        self.active = 0

    def enter(self) -> None:
        with self.condition:
            ticket = self.next_ticket
            self.next_ticket += 1
            while ticket != self.serving:
                self.condition.wait()
            self.active = 1

    def leave(self) -> None:
        with self.condition:
            self.active = 0
            self.serving += 1
            self.condition.notify_all()

    def snapshot(self) -> dict[str, int]:
        with self.condition:
            return {
                "running": self.active,
                "waiting": max(0, self.next_ticket - self.serving - self.active),
            }


AI_QUEUE = FIFOAIQueue()


def queued_ai_job(func):
    def wrapped(self, *args, **kwargs):
        AI_QUEUE.enter()
        try:
            return func(self, *args, **kwargs)
        finally:
            AI_QUEUE.leave()

    return wrapped


def load_json(path: Path) -> dict:
    with path.open(encoding="utf-8-sig") as f:
        return json.load(f)


def save_json(path: Path, data: dict) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def cfg() -> dict:
    return load_json(CONFIG_PATH)


def ollama_tune(payload: dict) -> dict:
    """Ollama dùng chung GPU 12GB với ComfyUI: nhả model ngay sau khi trả lời và giới hạn context.

    Mặc định Ollama giữ model 5 phút với context cực lớn (qwen3.5:4b chiếm ~8,9GB) → Qwen Image
    phải tráo VRAM, một ảnh kẹt >15 phút (đo 09/10). Chỉnh qua config: ollama_keep_alive, ollama_num_ctx.
    """
    conf = cfg()
    out = dict(payload)
    out.setdefault("keep_alive", conf.get("ollama_keep_alive", 0))
    opts = dict(out.get("options") or {})
    opts.setdefault("num_ctx", int(conf.get("ollama_num_ctx", 8192)))
    out["options"] = opts
    return out


def styles() -> dict:
    return load_json(STYLES_PATH)


def characters() -> dict:
    if not CHARS_PATH.exists():
        return {}
    return load_json(CHARS_PATH)


def scenes() -> dict:
    if not SCENES_PATH.exists():
        return {}
    return load_json(SCENES_PATH)


def expand_i2i_act_prompt(prompt: str) -> tuple[str, str, str]:
    """Giữ nguyên prompt người dùng (bảng alias act đã bỏ 06/12/2026). Trả (prompt, negative_thêm, alias)."""
    return (prompt or "").strip(), "", ""


def deduplicate_prompt_tags(text: str) -> str:
    """Loại bỏ các tag/từ khóa trùng lặp trong prompt (dựa trên dấu phẩy), giữ nguyên thứ tự."""
    if not text:
        return ""
    parts = [p.strip() for p in re.split(r"\s*,\s*", str(text)) if p.strip()]
    seen = set()
    unique = []
    for p in parts:
        low = p.lower()
        if low not in seen:
            seen.add(low)
            unique.append(p)
    return ", ".join(unique)


# Tag identity (mặt / tóc / mắt / quốc tịch…) — khi lock nhân vật thì gỡ khỏi prompt user.
_DEFAULT_IDENTITY_TAG_RES: list[re.Pattern[str]] = [
    # Quốc tịch / sắc tộc khác VN (giữ vietnamese / viet)
    re.compile(
        r"\b(korean|japanese|chinese|thai|filipina|filipino|indonesian|malaysian|"
        r"indian|pakistani|arab|middle[\s-]?eastern|persian|turkish|russian|ukrainian|"
        r"swedish|norwegian|danish|finnish|german|french|italian|spanish|british|"
        r"american|canadian|australian|european|caucasian|slavic|nordic|latina|latino|"
        r"hispanic|mexican|brazilian|african|ebony|black\s+(?:woman|girl|female)|"
        r"white\s+(?:woman|girl|female)|westerner|gaijin)\b",
        re.I,
    ),
    # Màu / kiểu tóc (để char prompt quyết)
    re.compile(
        r"\b((?:blonde|blond|redhead|auburn|ginger|black|dark|brown|light\s*brown|"
        r"brunette|pink|blue|purple|violet|silver|white|grey|gray|green|orange|red|"
        r"platinum|dyed|ombre|highlights?)\s+hair|hair\s+(?:color|colour)|"
        r"(?:short|long|bob|pixie|bald|buzz|ponytail|pigtails?|twin\s*tails?|"
        r"braid(?:ed|s)?|bun|afro|curly|straight|wavy|messy)\s+hair|"
        r"bangs|sidelocks|hair\s+ornament|(?:consistent\s*)?(?:[\w-]+\s+)?hairstyle)\b",
        re.I,
    ),
    # Màu mắt / đặc điểm mặt identity
    re.compile(
        r"\b((?:blue|green|grey|gray|hazel|red|amber|heterochromia|heterochromatic)\s+eyes?|"
        r"eye\s+color|freckles?|face\s+mole|beauty\s+mark|mole\s+on\s+face|"
        r"pale\s+skin|porcelain\s+skin|dark\s+skin|tan\s+skin|ebony\s+skin|"
        r"fair\s+skin|olive\s+skin|oval\s+face|round\s+face|sharp\s+jaw|"
        r"high\s+cheekbones|double\s+eyelids?)\b",
        re.I,
    ),
    # Tên nhân vật / idol khác (tránh tranh identity) — từ khóa chung
    re.compile(
        r"\b(celebrity|actress|idol|cosplayer|looks?\s+like|as\s+[A-Z][a-z]+)\b",
        re.I,
    ),
]


def _identity_tag_patterns(char: dict) -> list[re.Pattern[str]]:
    patterns = list(_DEFAULT_IDENTITY_TAG_RES)
    for raw in char.get("strip_tag_patterns") or []:
        try:
            patterns.append(re.compile(str(raw), re.I))
        except re.error:
            continue
    return patterns


_MALE_PART_RE = re.compile(
    r"\b(1boy|2boys|1man|2men|boy|man|male|"
    r"husband|boyfriend|masculine|stubble|beard)\b",
    re.I,
)
_FEMALE_LEAD_RE = re.compile(r"\b(1girl|woman|female)\b", re.I)
def apply_cast_guard(
    prompt: str,
    *,
    img2img: bool = False,
    lock_nam: bool = False,
) -> tuple[str, str]:
    """Giữ nguyên prompt (logic ép cast nhiều người đã bỏ 06/12/2026). Trả (prompt, negative_thêm)."""
    return prompt or "", ""


def filter_couple_safe_neg(text: str) -> str:
    return text or ""


def strip_identity_tags(prompt: str, char: dict | None = None) -> tuple[str, list[str]]:
    """Gỡ tag miêu tả mặt/tóc/mắt/quốc tịch khỏi prompt user. Trả (prompt_sạch, tags_đã_gỡ).

    Không gỡ cụm đang tả nam/đối tác — lock the character từng xóa short dark hair / sharp jaw
    của nhân vật nam.
    """
    text = (prompt or "").strip()
    if not text:
        return "", []
    patterns = _identity_tag_patterns(char or {})
    keep: list[str] = []
    stripped: list[str] = []
    in_male_clause = False
    parts = re.split(r"\s*,\s*", text)
    for part in parts:
        p = part.strip()
        if not p:
            continue
        if _FEMALE_LEAD_RE.search(p) and not _MALE_PART_RE.search(p):
            in_male_clause = False
        if _MALE_PART_RE.search(p):
            in_male_clause = True
            keep.append(p)
            continue
        if in_male_clause:
            keep.append(p)
            continue
        hit = any(rx.search(p) for rx in patterns)
        if hit:
            stripped.append(p)
        else:
            keep.append(p)
    return ", ".join(keep), stripped


def resolve_character_prompt(
    char: dict,
    style_id: str | None = None,
    *,
    instantid: bool = False,
) -> str:
    """Chọn prompt nhân vật: photoreal/InstantID dùng bản riêng (tránh tag anime 1girl)."""
    st = styles().get(style_id or "", {}) if style_id else {}
    engine = (st.get("engine") or "").strip()
    if instantid or engine == "sdxl_instantid":
        iid = (char.get("prompt_instantid") or "").strip()
        if iid:
            return iid
        photo = (char.get("prompt_photoreal") or "").strip()
        if photo:
            return photo
    if engine in ("sdxl", "sdxl_lora", "sdxl_instantid", "qwen_image21"):
        photo = (char.get("prompt_photoreal") or "").strip()
        if photo:
            return photo
    return (char.get("prompt") or "").strip()


def apply_character_lock(
    prompt: str,
    character_id: str | None,
    style_id: str | None = None,
    *,
    instantid: bool = False,
    img2img: bool = False,
    lock_nam: bool = False,
) -> tuple[str, str, list[str], str]:
    """Lock nhân vật: gỡ identity lạ khỏi prompt user, rồi gắn char prompt đầu.

    Trả (prompt_cuối, char_prompt, tags_đã_gỡ, cast_negative).
    """
    prompt = (prompt or "").strip()
    cid = (character_id or "").strip()
    if not cid:
        guarded, cast_neg = apply_cast_guard(prompt, img2img=img2img, lock_nam=lock_nam)
        return guarded, "", [], cast_neg
    chars = characters()
    if cid not in chars:
        raise ValueError(f"Nhân vật không tồn tại: {cid}")
    char = chars[cid]
    # Img2Img uses a soft identity anchor: hair/eyes/jewellery and adult identity stay,
    # while fixed face geometry is deliberately omitted so successive variants do not
    # become a hundred copies of the same frozen expression.
    st_engine = ((styles().get(style_id or "") or {}).get("engine") or "").strip()
    if img2img and st_engine == "qwen_image21":
        # Qwen edit: ảnh nguồn giữ identity — dùng photoreal, tránh tag anime 1girl.
        char_prompt = (
            (char.get("prompt_photoreal") or "").strip()
            or (char.get("prompt_instantid") or "").strip()
            or resolve_character_prompt(char, style_id, instantid=instantid)
        )
    else:
        char_prompt = ((char.get("prompt_img2img") or "").strip() if img2img else "") or resolve_character_prompt(char, style_id, instantid=instantid)
    if not char_prompt:
        guarded, cast_neg = apply_cast_guard(prompt, img2img=img2img, lock_nam=lock_nam)
        return guarded, "", [], cast_neg
    if not prompt:
        guarded, cast_neg = apply_cast_guard(char_prompt, img2img=img2img, lock_nam=lock_nam)
        return guarded, char_prompt, [], cast_neg

    # Gỡ đoạn trùng mọi biến thể char prompt (anime + photoreal) nếu user dán sẵn
    cleaned = prompt
    for variant in {
        (char.get("prompt") or "").strip(),
        (char.get("prompt_photoreal") or "").strip(),
        (char.get("prompt_instantid") or "").strip(),
        char_prompt,
    }:
        if variant and variant.lower() in cleaned.lower():
            cleaned = re.sub(re.escape(variant), "", cleaned, flags=re.I)
            cleaned = re.sub(r"\s*,\s*,\s*", ", ", cleaned).strip(" ,")

    # Gỡ các mẩu rác lặp do hệ thống cũ sinh ra
    cleaned = re.sub(r"\((?:long\s+)?wavy\s+(?:chestnut\s+|light\s+)?(?:ash-)?brown\s+hair:[\d.]+\)", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\(rich\s+brown\s+hair:[\d.]+\)", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\bnatural light ash-brown hair\b", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\bconsistent\s*(?:the character\s*)?hairstyle\b", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(?:the character\s+)?is the one primary female lead.*?(?:or swap gender|female replacing male)\b[,;]?", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\bpreserve the source image.*?gender-swap subjects\b[,;]?", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\bsame number of people as the source image.*?gender-swap subjects\b[,;]?", "", cleaned, flags=re.I)

    # Gỡ tên nhân vật đã lock nếu lặp trong phần user
    label = (char.get("label") or "").strip()
    if label:
        cleaned = re.sub(rf"\b{re.escape(label)}\b", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*,\s*,\s*", ", ", cleaned).strip(" ,")

    cleaned, stripped = strip_identity_tags(cleaned, char)

    # Gỡ các thuộc tính cơ thể của char_prompt nếu còn sót trong cleaned để tránh nhân bản
    char_body_tags: set[str] = set()
    cleaned_parts = [p.strip() for p in re.split(r"\s*,\s*", cleaned) if p.strip()]
    cleaned_parts = [p for p in cleaned_parts if p.lower() not in char_body_tags]
    cleaned = deduplicate_prompt_tags(", ".join(cleaned_parts))

    if not cleaned:
        guarded, cast_neg = apply_cast_guard(char_prompt, img2img=img2img, lock_nam=lock_nam)
        return guarded, char_prompt, stripped, cast_neg
    # Img2Img: act/cảnh user đứng trước — CLIP ưu tiên token đầu; lock nhân vật chỉ neo nhẹ phía sau.
    if img2img:
        final_prompt = deduplicate_prompt_tags(f"{cleaned}, {char_prompt}")
    else:
        final_prompt = deduplicate_prompt_tags(f"{char_prompt}, {cleaned}")
    guarded, cast_neg = apply_cast_guard(final_prompt, img2img=img2img, lock_nam=lock_nam)
    return guarded, char_prompt, stripped, cast_neg


class ComfyRejectedError(RuntimeError):
    """ComfyUI trả HTTP lỗi (vd 400 thiếu model/node). Không phải lỗi kết nối."""

    def __init__(self, message: str, status: int = 400, http_code: int | None = None, detail: object = None):
        super().__init__(message)
        self.status = status
        self.http_code = http_code
        self.detail = detail


def _short(text: object, limit: int = 220) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t if len(t) <= limit else t[: limit - 1] + "…"


def summarize_comfy_error_body(data: object) -> str:
    """Tóm tắt body JSON lỗi của ComfyUI (error + node_errors) thành tiếng Việt dễ đọc."""
    if not isinstance(data, dict):
        return _short(data) or "không rõ lý do"
    items: list[str] = []
    node_errors = data.get("node_errors") or {}
    if isinstance(node_errors, dict):
        for nid, info in node_errors.items():
            if not isinstance(info, dict):
                continue
            ctype = info.get("class_type") or "?"
            for err in info.get("errors") or []:
                if not isinstance(err, dict):
                    continue
                etype = str(err.get("type") or "")
                details = str(err.get("details") or err.get("message") or "")
                if etype == "value_not_in_list":
                    m = re.match(r"\s*([\w.]+)\s*:\s*'?(.*?)'?\s+not in\b", details)
                    if m:
                        items.append(f"node {nid} ({ctype}) thiếu {m.group(1)} = {m.group(2)} trên máy ComfyUI")
                        continue
                items.append(f"node {nid} ({ctype}): {_short(details or etype, 160)}")
    err = data.get("error")
    if isinstance(err, dict):
        etype = str(err.get("type") or "")
        extra = err.get("extra_info") or {}
        ctype = extra.get("class_type") if isinstance(extra, dict) else None
        if etype in {"missing_node_type", "invalid_prompt"} and ctype:
            items.insert(0, f"thiếu node {ctype} (chưa cài custom node hoặc ComfyUI cũ)")
        elif not items:
            items.append(_short(err.get("message") or etype or err, 200) + (
                f" ({_short(err.get('details'), 120)})" if err.get("details") else ""
            ))
    elif err and not items:
        items.append(_short(err, 200))
    return "; ".join(items[:6]) or "không rõ lý do"


def comfy_http_error(e: urllib.error.HTTPError) -> ComfyRejectedError:
    raw = b""
    try:
        raw = e.read() or b""
    except Exception:
        pass
    data: object = None
    try:
        data = json.loads(raw.decode("utf-8", "replace")) if raw else None
    except Exception:
        data = raw.decode("utf-8", "replace")[:500]
    summary = summarize_comfy_error_body(data) if data else f"HTTP {e.code} {e.reason}"
    status = 400 if 400 <= int(e.code or 0) < 500 else 502
    return ComfyRejectedError(f"ComfyUI từ chối workflow: {summary}", status=status, http_code=e.code, detail=data)


def comfy(path: str, method: str = "GET", data: dict | None = None, timeout: int = 60):
    base = cfg()["comfy_url"].rstrip("/")
    body = None
    headers = {}
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=body, headers=headers, method=method)
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        # HTTPError là con của URLError: phải tách riêng, không thì 400 thiếu model
        # bị báo nhầm thành "Không nối được ComfyUI".
        raise comfy_http_error(e) from None
    with r:
        raw = r.read()
        if not raw:
            return None
        ctype = r.headers.get("Content-Type", "")
        if "application/json" in ctype or raw[:1] in (b"{", b"["):
            return json.loads(raw.decode("utf-8"))
        return raw


def comfy_ok() -> bool:
    try:
        comfy("/system_stats", timeout=3)
        return True
    except Exception:
        return False


def ensure_comfy_running() -> bool:
    if comfy_ok():
        return True
    bat = (COMFY_DIR / "start_comfyui.bat")
    if bat.exists():
        try:
            print("  [AUTO] ComfyUI chua bat -> Dang tu dong khoi dong ComfyUI ngam (cong 8188)...", flush=True)
            import subprocess
            subprocess.Popen(["cmd.exe", "/c", str(bat)], cwd=str(bat.parent))
            return True
        except Exception as e:
            print(f"  [AUTO] Khong the tu khoi dong ComfyUI: {e}", flush=True)
    return False


def ollama_ok() -> bool:
    try:
        base = cfg().get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
        req = urllib.request.Request(base + "/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=2) as r:
            json.loads(r.read().decode("utf-8"))
        return True
    except Exception:
        return False


def translate_vi_to_en_prompt(vi_text: str) -> str:
    """Dịch / viết lại tiếng Việt thành prompt tiếng Anh (tag) cho ComfyUI qua Ollama local."""
    text = (vi_text or "").strip()
    if not text:
        return ""
    conf = cfg()
    base = conf.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    model = conf.get("ollama_translate_model", "qwen3.5:4b")
    system = (
        "You convert Vietnamese scene descriptions into English image-generation prompts "
        "for Stable Diffusion / ComfyUI / Anima.\n"
        "RULES:\n"
        "1) Output ONLY comma-separated English tags/phrases. No markdown, no quotes, no Vietnamese, no preamble.\n"
        "2) Translate ONLY details explicitly requested by the user. Do not add mood, quality, camera, lighting or style tags that are absent from the input.\n"
        "3) If the user names a character, keep the name."
    )
    payload = {
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0.1, "num_predict": 350},
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": (
                    "Vietnamese description:\n"
                    f"{text}\n\n"
                    "English prompt tags:"
                ),
            },
        ],
    }
    req = urllib.request.Request(
        base + "/api/chat",
        data=json.dumps(ollama_tune(payload)).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = ((data.get("message") or {}).get("content") or "").strip()
    # bỏ thinking / fence nếu model thích làm màu
    out = re.sub(r"<think>[\s\S]*?</think>", "", out, flags=re.I)
    out = re.sub(r"^```(?:\w+)?\s*", "", out)
    out = re.sub(r"\s*```$", "", out)
    out = out.strip().strip('"').strip("'")
    # Model nhỏ đôi khi chèn tiếng Việt; lọc trước khi đưa prompt sang ComfyUI.
    out = ", ".join(p for p in (x.strip() for x in out.split(",")) if p and not re.search(r"[à-ỹÀ-Ỹ]", p))
    if not out:
        raise RuntimeError("Ollama trả về prompt rỗng")
    return out


def strip_ai_refusal(text: str) -> str:
    """Loại bỏ các đoạn text từ chối đạo đức của Ollama nếu bị dính vào prompt."""
    if not text:
        return ""
    cleaned = re.sub(
        r"(?:No tags were generated|As an AI assistant|I cannot generate|I am unable to generate|The prompt contains explicit|I cannot fulfill).*?(?:[\.\n]|$)",
        "",
        text,
        flags=re.I,
    )
    cleaned = re.sub(r"\s*,\s*,\s*", ", ", cleaned).strip(" ,")
    return cleaned


_VN_CHAR_RE = re.compile(
    r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]",
    re.I,
)
def looks_vietnamese(text: str) -> bool:
    return bool(_VN_CHAR_RE.search(text or ""))


def ensure_en_prompt(text: str, warnings: list[str] | None = None) -> str:
    """Nếu có tiếng Việt thì dịch tag EN; không thì giữ nguyên. Ollama hỏng → giữ chữ gốc + cảnh báo."""
    raw = (text or "").strip()
    if not raw:
        return ""
    if not looks_vietnamese(raw):
        return raw
    try:
        out = (translate_vi_to_en_prompt(raw) or "").strip()
        return out or raw
    except Exception as e:
        print(f"[studio] translate skip: {e}", flush=True)
        if warnings is not None:
            warnings.append(f"Không dịch được tiếng Việt bằng Ollama ({_short(e, 120)}) — dùng nguyên chữ gốc.")
        return raw


def grok_cli() -> Path:
    for cand in (
        Path((cfg().get("grok_exe") or "").strip()) if cfg().get("grok_exe") else None,
        GROK_EXE,
        Path.home() / ".local" / "bin" / "grok-mem",
    ):
        if cand and cand.exists():
            return cand
    raise RuntimeError("Không thấy grok.exe (~/.grok/bin/grok.exe). Mở Grok TUI một lần rồi thử lại.")


def grok_text(instruction: str, *, timeout_s: int = 180) -> str:
    """Grok CLI text-only (OAuth). Cấm kêu image_edit/image_gen."""
    text = (instruction or "").strip()
    if not text:
        raise RuntimeError("Thiếu instruction cho Grok")
    tmp = Path(tempfile.mkdtemp(prefix="cps_grok_txt_")) / "prompt.txt"
    tmp.write_text(
        "Do NOT call image_edit, image_gen, image_to_video, or any image tool. "
        "Text only.\n\n" + text,
        encoding="utf-8",
    )
    cmd = [
        str(grok_cli()),
        "--prompt-file",
        str(tmp),
        "--always-approve",
        "--no-subagents",
        "--output-format",
        "json",
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    if proc.returncode != 0 and not raw:
        raise RuntimeError(f"grok exit {proc.returncode}")
    try:
        blob = json.loads(raw)
        out = str(blob.get("text") or "")
    except Exception:
        out = raw
    out = re.sub(r"<think>[\s\S]*?</think>", "", out, flags=re.I).strip()
    if not out:
        raise RuntimeError("Grok trả về rỗng")
    return out


def grok_plan_prompts(
    *,
    direction: str,
    mode: str,
    count: int,
    source_prompt: str = "",
) -> list[dict]:
    """Grok viết N prompt Comfy (tag EN). Không gen ảnh."""
    n = max(1, min(int(count or 4), 8))
    mode = (mode or "after_scene").strip().lower()
    instruction = (
        "You write ComfyUI / Anima / Pony image prompts for a photo studio.\n"
        f"Return ONLY a JSON array of exactly {n} objects, each with keys "
        "title (short Vietnamese) and prompt (comma-separated English visual tags).\n"
        "No markdown fences, no commentary, no image tools.\n"
        "Keep the same subject and location unless asked otherwise.\n"
        f"Mode: {mode}\n"
        f"User direction:\n{direction or '(none)'}\n"
        f"Source image prompt/metadata:\n{source_prompt or '(none)'}\n"
    )
    raw = grok_text(instruction, timeout_s=180)
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end <= start:
        raise RuntimeError("Grok không trả JSON prompt")
    parsed = json.loads(raw[start : end + 1])
    if not isinstance(parsed, list):
        raise RuntimeError("Grok không trả mảng prompt")
    out: list[dict] = []
    for i, item in enumerate(parsed[:n]):
        if isinstance(item, str):
            prompt = item.strip()
            title = f"Hướng {i + 1}"
        elif isinstance(item, dict):
            prompt = str(item.get("prompt") or item.get("text") or "").strip()
            title = str(item.get("title") or item.get("label") or f"Hướng {i + 1}").strip()[:48]
        else:
            continue
        prompt = deduplicate_prompt_tags(prompt)
        if prompt:
            out.append({"id": i + 1, "title": title or f"Hướng {i + 1}", "prompt": prompt})
    if not out:
        raise RuntimeError("Grok không viết được prompt hợp lệ")
    return out


def grok_imagine_edits(source: Path, prompts: list[str], *, chain: bool = True) -> list[Path]:
    """Gọi Grok CLI (OAuth SuperGrok) dùng image_edit — không Ollama, không Comfy."""
    src = source.resolve()
    if not src.exists():
        raise RuntimeError(f"Không thấy ảnh nguồn: {src}")
    prompts = [p.strip() for p in prompts if str(p).strip()]
    if not prompts:
        raise RuntimeError("Chưa có hướng để Grok sửa ảnh")
    lines = [
        "You MUST call the image_edit tool. Do not write Python. Do not use image_gen. Do not use ComfyUI.",
        f"Source image absolute path: {src}",
        f"Make {len(prompts)} edits.",
        "Chain edits: edit 1 uses the source; edit 2 uses edit 1 output, and so on." if chain
        else "Every edit uses the SAME original source image (do not chain).",
        "Keep the same person, face, hair, location and art style unless the prompt asks to change them.",
        "Prompts:",
    ]
    for i, p in enumerate(prompts, 1):
        lines.append(f"{i}) {p}")
    lines.append(
        "When every image_edit has finished, print exactly:\nPATHS\n"
        "then one absolute filesystem path per line, in order."
    )
    prompt_text = "\n".join(lines)
    tmp = Path(tempfile.mkdtemp(prefix="cps_grok_")) / "prompt.txt"
    tmp.write_text(prompt_text, encoding="utf-8")
    cmd = [
        str(grok_cli()),
        "--prompt-file",
        str(tmp),
        "--always-approve",
        "--no-subagents",
        "--output-format",
        "json",
    ]
    print(f"[studio] grok imagine edits n={len(prompts)} src={src.name}", flush=True)
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
    )
    raw = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0 and "PATHS" not in raw:
        raise RuntimeError((proc.stderr or proc.stdout or f"grok exit {proc.returncode}")[-800:])
    paths = parse_grok_result_paths(raw)
    if len(paths) < 1:
        raise RuntimeError("Grok không trả path ảnh. Output: " + raw[-500:])
    return paths


def parse_grok_result_paths(raw: str) -> list[Path]:
    text = raw or ""
    try:
        blob = json.loads(text.strip())
        text = str(blob.get("text") or text)
    except Exception:
        pass
    found: list[Path] = []
    # PATHS block
    m = re.search(r"PATHS\s*\n((?:[^\n]+\n?)+)", text, re.I)
    block = m.group(1) if m else text
    for line in block.splitlines():
        line = line.strip().strip('"').strip("'").rstrip(",")
        line = line.replace("\\\\", "\\")
        if re.search(r"\{['\"]ok['\"]", line):
            try:
                obj = json.loads(line)
                line = str(obj.get("path") or "")
            except Exception:
                jm = re.search(r'"path"\s*:\s*"([^"]+)"', line)
                line = jm.group(1).replace("\\\\", "\\") if jm else ""
        if not line:
            continue
        p = Path(line)
        if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} and p.exists():
            found.append(p)
    # fallback: quoted image paths in session images folders
    if not found:
        for jm in re.finditer(r"[A-Za-z]:\\\\[^\s\"']+\\images\\\\\d+\.(?:png|jpg|jpeg|webp)", text, re.I):
            p = Path(jm.group(0).replace("\\\\", "\\"))
            if p.exists():
                found.append(p)
        for jm in re.finditer(r"[A-Za-z]:\\[^\s\"']+\\images\\\d+\.(?:png|jpg|jpeg|webp)", text, re.I):
            p = Path(jm.group(0))
            if p.exists() and p not in found:
                found.append(p)
    # unique keep order
    uniq: list[Path] = []
    seen = set()
    for p in found:
        key = str(p.resolve()).lower()
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def import_grok_image(src: Path, meta: dict) -> dict:
    """Copy ảnh Grok vào output Studio + sidecar json (để thư viện đọc)."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    ext = src.suffix.lower() if src.suffix else ".jpg"
    if ext == ".jpeg":
        ext = ".jpg"
    name = f"{stamp}_grok_{meta.get('seed') or 'x'}_{src.stem}{ext}"
    dest = OUT_DIR / name
    shutil.copy2(src, dest)
    meta = dict(meta)
    meta.update({
        "filename": dest.name,
        "engine": "grok_imagine",
        "style_id": meta.get("style_id") or "grok_imagine",
        "style_label": "Grok Imagine",
        "kind": "image",
    })
    (OUT_DIR / f"{dest.name}.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "filename": dest.name,
        "url": f"/output/{urllib.parse.quote(dest.name)}",
        "seed": meta.get("seed"),
        "style_id": "grok_imagine",
        "style_label": "Grok Imagine",
        "positive": meta.get("positive") or meta.get("prompt_en") or "",
        "kind": "image",
        "engine": "grok_imagine",
        "mtime": int(dest.stat().st_mtime),
    }


def action_beats(action_en: str, batch: int) -> list[str]:
    """Batch nhiều tấm cùng một hành động."""
    action = (action_en or "").strip()
    n = max(1, int(batch or 1))
    if n == 1:
        return [action]
    return [action] * n


def plan_after_scene_prompt(scene_description: str, base_prompt: str) -> str:
    """Dùng model text lớn hơn để biến mô tả hiện tại thành prompt cảnh kế tiếp."""
    conf = cfg()
    base = conf.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    model = conf.get("ollama_scene_model", "qwen3:14b")
    payload = {
        "model": model, "stream": False, "think": False,
        "options": {"temperature": 0.45, "num_predict": 280},
        "messages": [
            {"role": "system", "content": (
                "You are a visual continuity director. Write ONLY comma-separated English image prompt phrases. "
                "The USER DIRECTION is the main change — implement it literally. "
                "Keep the same person, location and camera distance. Do not invent a new camera angle. "
                "Never invent a new character. No explanation, no markdown."
            )},
            {"role": "user", "content": f"Original prompt: {base_prompt}\nCurrent image description: {scene_description}\nNext shot prompt:"},
        ],
    }
    req = urllib.request.Request(base + "/api/chat", data=json.dumps(ollama_tune(payload)).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = ((data.get("message") or {}).get("content") or "").strip()
    out = re.sub(r"<think>[\s\S]*?</think>|```(?:\w+)?|```", "", out, flags=re.I).strip().strip('"').strip("'")
    if not out:
        raise RuntimeError("Model lập cảnh trả về rỗng")
    return out


def plan_prompt_variants(
    base_prompt: str,
    *,
    direction: str = "",
    count: int = 4,
    scene_caption: str = "",
) -> list[dict]:
    """Sinh vài hướng prompt khác nhau từ ảnh/prompt gốc (Ollama)."""
    if not ollama_ok():
        raise RuntimeError("Ollama chưa chạy (cần để viết biến thể prompt)")
    conf = cfg()
    base = conf.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    model = (
        conf.get("ollama_variant_model")
        or conf.get("ollama_scene_model")
        or conf.get("ollama_translate_model")
        or "qwen3.5:4b"
    )
    n = max(2, min(int(count or 4), 6))
    direction = (direction or "").strip()
    scene_caption = (scene_caption or "").strip()
    system = (
        "You are a creative director for ComfyUI image prompts (Anima / SDXL / Pony). "
        f"Return EXACTLY {n} alternate directions based on the source shot. "
        "Each variant must keep the same main character identity, "
        "but change story beat, pose, camera, or mood so they feel like different posts in one series. "
        "Output ONLY a JSON array of objects with keys title (short Vietnamese label) and prompt "
        "(comma-separated English visual tags). No markdown fences, no commentary."
    )
    user_parts = [f"Source prompt:\n{base_prompt.strip() or '(empty)'}"]
    if scene_caption:
        user_parts.append(f"Image caption:\n{scene_caption}")
    if direction:
        user_parts.append(f"User direction / desired spin:\n{direction}")
    user_parts.append(f"Write {n} variants now as JSON array:")
    payload = {
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0.55, "num_predict": 900},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ],
    }
    req = urllib.request.Request(
        base + "/api/chat",
        data=json.dumps(ollama_tune(payload)).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = ((data.get("message") or {}).get("content") or "").strip()
    out = re.sub(r"<think>[\s\S]*?</think>", "", out, flags=re.I).strip()
    out = re.sub(r"^```(?:json|JSON)?\s*", "", out)
    out = re.sub(r"\s*```$", "", out).strip()
    start = out.find("[")
    end = out.rfind("]")
    if start < 0 or end <= start:
        raise RuntimeError("Model biến thể không trả JSON hợp lệ")
    parsed = json.loads(out[start : end + 1])
    if not isinstance(parsed, list):
        raise RuntimeError("Model biến thể không trả mảng")
    variants: list[dict] = []
    for i, item in enumerate(parsed[:n]):
        if isinstance(item, str):
            prompt = item.strip()
            title = f"Hướng {i + 1}"
        elif isinstance(item, dict):
            prompt = str(item.get("prompt") or item.get("text") or "").strip()
            title = str(item.get("title") or item.get("label") or f"Hướng {i + 1}").strip()[:48]
        else:
            continue
        prompt = deduplicate_prompt_tags(prompt)
        if prompt:
            variants.append({"id": i + 1, "title": title or f"Hướng {i + 1}", "prompt": prompt})
    if len(variants) < 2:
        raise RuntimeError("Chưa đủ biến thể hợp lệ từ model")
    return variants


def rewrite_prompt_with_context(base_prompt: str, addendum_vi: str = "", *, locked_character_profile: str = "") -> tuple[str, str]:
    """Dùng Ollama local hòa phần bổ sung vào prompt và sửa mô tả nhân vật mâu thuẫn."""
    base_prompt = strip_ai_refusal(base_prompt or "").strip()
    addendum_vi = (addendum_vi or "").strip()
    locked_character_profile = (locked_character_profile or "").strip()
    if not base_prompt and not addendum_vi and not locked_character_profile:
        return "", ""
    conf = cfg()
    ollama_base = conf.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    model = conf.get("ollama_translate_model", "qwen3.5:4b")
    system = (
        "Edit image prompts. Return only valid JSON with string keys prompt (complete revised English prompt) "
        "and translated_addendum (only the requested Vietnamese addition in English).\\n"
        "Preserve intended scene, action, clothing, composition, camera and style from the current prompt. "
        "Integrate the addition where it belongs; remove duplication and resolve contradictions instead of "
        "appending a competing description. Translate only what was asked. Never invent details.\\n"
        "If locked_character_profile is supplied, it is the single authority for the main female subject's "
        "adult age, identity, nationality, face, skin, hair, eyes and body. Replace conflicting female-subject "
        "descriptions with that profile. Do not apply it to a male partner. Keep the requested action and scene. "
        "Do not add explanations or markdown."
    )
    user = json.dumps({
        "current_prompt": base_prompt,
        "additional_details_vietnamese": addendum_vi,
        "locked_character_profile": locked_character_profile,
    }, ensure_ascii=False)
    payload = {
        "model": model, "stream": False, "think": False, "format": "json",
        "options": {"temperature": 0.1, "num_predict": 1800},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    req = urllib.request.Request(
        ollama_base + "/api/chat", data=json.dumps(ollama_tune(payload)).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as response:
        data = json.loads(response.read().decode("utf-8"))
    raw = ((data.get("message") or {}).get("content") or "").strip()
    raw = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.I).strip()
    result = json.loads(raw)
    revised = strip_ai_refusal(str(result.get("prompt") or "")).strip()
    translated = strip_ai_refusal(str(result.get("translated_addendum") or "")).strip()
    if not revised:
        raise RuntimeError("Model local chưa trả được prompt hoàn chỉnh")
    if addendum_vi and not translated:
        translated = strip_ai_refusal(translate_vi_to_en_prompt(addendum_vi)).strip()
    if addendum_vi and not translated:
        raise RuntimeError("Model local chưa dịch được phần bổ sung")
    return revised, translated


def character_lock_profile(character_id: str | None, style_id: str | None = None) -> str:
    if (character_id or "").strip() != "main_character":
        return ""
    char = characters().get("main_character") or {}
    return resolve_character_prompt(char, style_id) or (char.get("prompt") or "").strip()


def merge_prompt(en: str, vi: str, *, locked_character_profile: str = "") -> tuple[str, str]:
    """Gộp và chỉnh prompt theo ngữ cảnh bằng Ollama local."""
    return rewrite_prompt_with_context(en, vi, locked_character_profile=locked_character_profile)


def build_prompt_text(user_prompt: str, style: dict) -> str:
    user = user_prompt.strip()
    prefix = (style.get("prefix") or "").strip()
    if not prefix:
        return deduplicate_prompt_tags(user)
    if not user:
        return deduplicate_prompt_tags(prefix)
    if prefix.lower() in user.lower():
        user = re.sub(re.escape(prefix), "", user, flags=re.I).strip(" ,")
    return deduplicate_prompt_tags(f"{prefix}, {user}")


def finalize_image_save(
    graph: dict,
    *,
    image_node: str,
    style_id: str,
    prefix: str,
    upscale: bool,
) -> str:
    """Gắn SaveImage; nếu upscale thì ImageUpscaleWithModel trước. Trả node save id."""
    img_ref = [image_node, 0]
    if upscale:
        up_model = cfg().get("upscale_model", "4x-UltraSharp.pth")
        graph["90"] = {
            "class_type": "UpscaleModelLoader",
            "inputs": {"model_name": up_model},
        }
        graph["91"] = {
            "class_type": "ImageUpscaleWithModel",
            "inputs": {
                "upscale_model": ["90", 0],
                "image": img_ref,
            },
        }
        img_ref = ["91", 0]
        save_prefix = f"{prefix}/{style_id}_up"
    else:
        save_prefix = f"{prefix}/{style_id}"
    graph["99"] = {
        "class_type": "SaveImage",
        "inputs": {
            "filename_prefix": save_prefix,
            "images": img_ref,
        },
    }
    return "99"


def parse_face_swap_flag(body: dict) -> bool:
    """Ghép mặt (ReActor) đã bỏ 06/12/2026 — luôn tắt."""
    return False


def maybe_attach_face_swap(
    graph: dict,
    meta: dict,
    *,
    image_node: str,
    ref_pairs: list[tuple[str, str]],
    enabled: bool,
) -> str:
    """Ghép mặt đã bỏ 06/12/2026: không gắn node nào, lưu thẳng ảnh của image_node."""
    meta["face_swap"] = None
    return image_node


def build_workflow(
    *,
    style_id: str,
    prompt: str,
    negative: str | None,
    width: int | None,
    height: int | None,
    seed: int | None,
    steps: int | None,
    upscale: bool = False,
    instantid: bool = False,
    disable_instantid: bool = False,
    force_engine: str | None = None,
    disable_anima_2pass: bool = False,
    ref_images: list[str] | None = None,
    qwen_identity_text: str = "",
    qwen_anchor_file: str | None = None,
    face_ref_file: str | None = None,
    qwen_latent_size: tuple[int, int] | None = None,
    warnings: list[str] | None = None,
    qwen_identity_locked: bool = False,
    face_swap: bool = True,
) -> tuple[dict, dict]:
    all_styles = styles()
    if style_id not in all_styles:
        raise ValueError(f"Style không tồn tại: {style_id}")
    st = all_styles[style_id]
    pos = deduplicate_prompt_tags(build_prompt_text(prompt, st))
    # Luôn giữ negative của style; cộng thêm negative user/nhân vật (không bị ghi đè).
    style_neg = (st.get("negative") or "").strip()
    user_neg = (negative or "").strip() if negative is not None else ""
    neg = deduplicate_prompt_tags(", ".join(p for p in (style_neg, user_neg) if p))
    w = int(width or st.get("width", 832))
    h = int(height or st.get("height", 1216))
    sd = int(seed) if seed is not None and int(seed) >= 0 else random.randint(1, 2**31 - 1)
    n_steps = int(steps or st.get("steps", 28))
    cfg_scale = float(st.get("cfg", 5.5))
    sampler = st.get("sampler", "dpmpp_2m")
    scheduler = st.get("scheduler", "karras")
    engine = force_engine or st.get("engine", "sdxl")
    if engine == "qwen_image21":
        preset_name = str(st.get("qwen_quality_preset") or "standard").strip().lower()
        preset = (st.get("qwen_presets") or {}).get(preset_name) or {}
        if steps is None:
            n_steps = int(preset.get("steps", n_steps))
        cfg_scale = float(preset.get("cfg", cfg_scale))
        sampler = preset.get("sampler", sampler)
        scheduler = preset.get("scheduler", scheduler)
    # InstantID (ép mặt từ ảnh) đã bỏ 06/12/2026: style SDXL InstantID chạy như SDXL thường.
    want_instantid = False
    if engine == "sdxl_instantid":
        engine = "sdxl"
    if want_instantid and engine in ("anima", "qwen_image21"):
        raise ValueError(
            "InstantID chỉ dùng với style ảnh thật SDXL (Epic / Juggernaut / RealVis…). "
            "Anima / Qwen 2.1 — tắt InstantID hoặc đổi style SDXL."
        )
    if want_instantid and engine in ("sdxl", "sdxl_lora", "sdxl_instantid"):
        engine = "sdxl_instantid"
    conf = cfg()
    prefix = conf.get("output_prefix", "prompt_studio")
    meta = {
        "style_id": style_id,
        "style_label": st.get("label", style_id),
        "seed": sd,
        "width": w,
        "height": h,
        "steps": n_steps,
        "positive": pos,
        "negative": neg,
        "engine": engine,
        "upscale": bool(upscale),
        "instantid": bool(want_instantid and engine == "sdxl_instantid"),
    }

    if engine == "anima":
        graph = {
            "1": {
                "class_type": "UNETLoader",
                "inputs": {
                    "unet_name": st["unet"],
                    "weight_dtype": "default",
                },
            },
            "3": {
                "class_type": "CLIPLoader",
                "inputs": {
                    "clip_name": st["clip"],
                    "type": "stable_diffusion",
                    "device": "default",
                },
            },
            "7": {
                "class_type": "VAELoader",
                "inputs": {"vae_name": st["vae"]},
            },
        }
        model_ref: list = ["1", 0]
        clip_ref: list = ["3", 0]
        for i, lora in enumerate(st.get("loras") or []):
            node_id = f"2{chr(ord('a') + i)}"
            graph[node_id] = {
                "class_type": "LoraLoader",
                "inputs": {
                    "model": model_ref,
                    "clip": clip_ref,
                    "lora_name": lora["name"],
                    "strength_model": float(lora.get("strength", 1.0)),
                    "strength_clip": float(lora.get("strength", 1.0)),
                },
            }
            model_ref = [node_id, 0]
            clip_ref = [node_id, 1]
        graph["5"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": pos, "clip": clip_ref},
        }
        graph["20"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": neg, "clip": clip_ref},
        }
        graph["8"] = {
            "class_type": "EmptySD3LatentImage",
            "inputs": {"width": w, "height": h, "batch_size": 1},
        }
        graph["9"] = {
            "class_type": "KSampler",
            "inputs": {
                "seed": sd,
                "steps": n_steps,
                "cfg": cfg_scale,
                "sampler_name": sampler,
                "scheduler": scheduler,
                "denoise": 1.0,
                "model": model_ref,
                "positive": ["5", 0],
                "negative": ["20", 0],
                "latent_image": ["8", 0],
            },
        }
        if disable_anima_2pass:
            graph["17"] = {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["9", 0], "vae": ["7", 0]},
            }
            meta["anima_2pass"] = False
        else:
            # 2-pass mặc định (graph đã chứng minh oral_refstyle): latent ×1.5 rồi refine 4 step.
            refine_scale = float(st.get("latent_upscale", 1.5))
            refine_steps = int(st.get("refine_steps", 4))
            refine_cfg = float(st.get("refine_cfg", 1.0))
            refine_denoise = float(st.get("refine_denoise", 0.4))
            graph["14"] = {
                "class_type": "LatentUpscaleBy",
                "inputs": {
                    "upscale_method": "nearest-exact",
                    "scale_by": refine_scale,
                    "samples": ["9", 0],
                },
            }
            graph["16"] = {
                "class_type": "KSampler",
                "inputs": {
                    "seed": sd,
                    "steps": refine_steps,
                    "cfg": refine_cfg,
                    "sampler_name": sampler,
                    "scheduler": scheduler,
                    "denoise": refine_denoise,
                    "model": model_ref,
                    "positive": ["5", 0],
                    "negative": ["20", 0],
                    "latent_image": ["14", 0],
                },
            }
            graph["17"] = {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["16", 0], "vae": ["7", 0]},
            }
            meta["anima_2pass"] = True
            meta["refine_steps"] = refine_steps
            meta["refine_cfg"] = refine_cfg
            meta["refine_denoise"] = refine_denoise
            meta["latent_upscale"] = refine_scale
        finalize_image_save(
            graph,
            image_node="17",
            style_id=style_id,
            prefix=prefix,
            upscale=upscale,
        )
        return graph, meta

    # Qwen Image 2.1 (GGUF DiT + INT8 TE) — txt2img
    if engine == "qwen_image21":
        resolution = int(st.get("resolution") or max(w, h) or 1024)
        graph = {
            "1": {
                "class_type": (st.get("qwen_loader") or "UnetLoaderGGUF"),
                "inputs": {"unet_name": st["unet"], **({"weight_dtype": "default"} if (st.get("qwen_loader") or "UnetLoaderGGUF") == "UNETLoader" else {})},
            },
            "2": {
                "class_type": "CLIPLoader",
                "inputs": {
                    "clip_name": st["clip"],
                    "type": "qwen_image",
                    "device": "default",
                },
            },
            "3": {
                "class_type": "VAELoader",
                "inputs": {"vae_name": st["vae"]},
            },
            "4": {
                "class_type": "QwenImage21Cache",
                "inputs": {
                    "model": ["1", 0],
                    "device": "auto",
                    "dtype": "default",
                },
            },
            "5": {
                "class_type": "TextEncodeQwenImage21",
                "inputs": {
                    "clip": ["2", 0],
                    "prompt": pos,
                    "negative_prompt": neg,
                    "vae": ["3", 0],
                    "resolution": resolution,
                },
            },
            "6": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": sd,
                    "steps": n_steps,
                    "cfg": cfg_scale,
                    "sampler_name": sampler,
                    "scheduler": scheduler,
                    "denoise": 1.0,
                    "model": ["4", 0],
                    "positive": ["5", 0],
                    "negative": ["5", 1],
                    "latent_image": ["5", 2],
                },
            },
            "7": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["6", 0], "vae": ["3", 0]},
            },
        }
        attach_qwen_loras(graph, st)
        # Style có cờ qwen_disable_default_refs: client không gửi ref → không ref.
        if ref_images is None and st.get("qwen_disable_default_refs"):
            ref_images = []
        ref_pairs = stage_qwen_ref_files_detailed(ref_images, warnings)
        # Ảnh mặt người dùng tải lên luôn là ref danh tính ĐẦU TIÊN (<image1>).
        if face_ref_file:
            ref_pairs = [("face_ref", face_ref_file)] + ref_pairs
        anchor_role = "visual"  # txt2img: ảnh neo luôn là neo hình (dáng/áo/ánh sáng)
        if qwen_anchor_file:
            ref_pairs = ref_pairs[: QWEN_REF_MAX - 1]
        else:
            ref_pairs = ref_pairs[:QWEN_REF_MAX]
        identity_refs = [staged for _, staged in ref_pairs]
        staged_refs = identity_refs + ([qwen_anchor_file] if qwen_anchor_file else [])
        anchor_index = len(staged_refs) if qwen_anchor_file else None
        if qwen_short_identity_mode(face_ref_file, identity_refs, qwen_identity_locked):
            # Ảnh mặt tải lên, hoặc có ref mà không khoá nhân vật → câu danh tính ngắn đặt đầu.
            qwen_prompt = compile_qwen_prompt(
                strip_photoreal_face_text(pos) if identity_refs else pos,
                ref_count=len(staged_refs),
                identity="" if identity_refs else qwen_identity_text,
                identity_ref_count=len(identity_refs),
                anchor_index=anchor_index,
                anchor_role=anchor_role,
                edit=False,
                neutral_name=bool(face_ref_file),
            )
            meta["qwen_prompt_mode"] = "short_identity"
        else:
            # Khoá nhân vật (không ảnh mặt tải lên) → đúng hành vi cũ (đo ArcFace tốt hơn).
            qwen_prompt = compile_qwen_prompt_legacy(
                pos,
                ref_count=len(staged_refs),
                identity=qwen_identity_text,
                identity_ref_count=len(identity_refs),
                anchor_index=anchor_index,
                edit=False,
            )
            meta["qwen_prompt_mode"] = "legacy"
        graph["5"]["inputs"]["prompt"] = qwen_prompt
        if staged_refs:
            attach_qwen_images(graph, te_node="5", filenames=staged_refs, start_index=1)
        if qwen_latent_size:
            # TextEncodeQwenImage21 chỉ ra latent vuông (resolution²) hoặc theo cỡ image_1.
            # Muốn đúng tỉ lệ: ảnh trống đúng cỡ → VAEEncode bằng VAE Qwen 2.1 (64 kênh, /16).
            # denoise = 1.0 nên nội dung latent không ảnh hưởng, chỉ lấy kích thước.
            lw, lh = (int(qwen_latent_size[0]), int(qwen_latent_size[1]))
            graph["8"] = {
                "class_type": "EmptyImage",
                "inputs": {"width": lw, "height": lh, "batch_size": 1, "color": 0},
            }
            graph["9"] = {
                "class_type": "VAEEncode",
                "inputs": {"pixels": ["8", 0], "vae": ["3", 0]},
            }
            graph["6"]["inputs"]["latent_image"] = ["9", 0]
            meta["width"], meta["height"] = lw, lh
            meta["qwen_latent"] = "empty_image_vae"
        meta["qwen_refs"] = staged_refs
        meta["used_refs"] = [orig for orig, _ in ref_pairs]
        meta["qwen_anchor_ref"] = qwen_anchor_file or ""
        meta["qwen_anchor_role"] = anchor_role if qwen_anchor_file else ""
        # Ghép mặt chính xác (HyperSwap) từ ref danh tính đầu tiên — trước upscale/SaveImage.
        save_from = maybe_attach_face_swap(graph, meta, image_node="7", ref_pairs=ref_pairs, enabled=face_swap)
        finalize_image_save(
            graph,
            image_node=save_from,
            style_id=style_id,
            prefix=prefix,
            upscale=upscale,
        )
        return graph, meta

    # SDXL (+ optional LoRA)
    if engine == "sdxl_lora":
        graph = {
            "1": {
                "class_type": "CheckpointLoaderSimple",
                "inputs": {"ckpt_name": st["ckpt"]},
            },
            "2": {
                "class_type": "LoraLoader",
                "inputs": {
                    "model": ["1", 0],
                    "clip": ["1", 1],
                    "lora_name": st["lora"],
                    "strength_model": float(st.get("lora_strength", 1.0)),
                    "strength_clip": float(st.get("lora_strength", 1.0)),
                },
            },
            "6": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": pos, "clip": ["2", 1]},
            },
            "7": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": neg, "clip": ["2", 1]},
            },
            "5": {
                "class_type": "EmptyLatentImage",
                "inputs": {"width": w, "height": h, "batch_size": 1},
            },
            "3": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": sd,
                    "steps": n_steps,
                    "cfg": cfg_scale,
                    "sampler_name": sampler,
                    "scheduler": scheduler,
                    "denoise": 1.0,
                    "model": ["2", 0],
                    "positive": ["6", 0],
                    "negative": ["7", 0],
                    "latent_image": ["5", 0],
                },
            },
            "8": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["3", 0], "vae": ["1", 2]},
            },
        }
        clip_ref = ["2", 1]
        clip_skip = int(st.get("clip_skip") or 0)
        if clip_skip:
            graph["12"] = {
                "class_type": "CLIPSetLastLayer",
                "inputs": {
                    "clip": clip_ref,
                    "stop_at_clip_layer": -abs(clip_skip),
                },
            }
            clip_ref = ["12", 0]
        graph["6"]["inputs"]["clip"] = clip_ref
        graph["7"]["inputs"]["clip"] = clip_ref
        if st.get("freeu", True):
            graph["4"] = {
                "class_type": "FreeU_V2",
                "inputs": {
                    "model": ["2", 0],
                    "b1": float(st.get("freeu_b1", 1.1)),
                    "b2": float(st.get("freeu_b2", 1.2)),
                    "s1": float(st.get("freeu_s1", 0.6)),
                    "s2": float(st.get("freeu_s2", 0.4)),
                },
            }
            graph["3"]["inputs"]["model"] = ["4", 0]
        finalize_image_save(
            graph,
            image_node="8",
            style_id=style_id,
            prefix=prefix,
            upscale=upscale,
        )
        return graph, meta

    # SDXL + InstantID (ép mặt từ ảnh _LOCKS)
    if engine == "sdxl_instantid":
        face_name = ensure_instantid_face(st)
        iid_file = (
            st.get("instantid_model")
            or conf.get("instantid_model")
            or "ip-adapter.bin"
        )
        cn_file = (
            st.get("instantid_controlnet")
            or conf.get("instantid_controlnet")
            or "instantid-controlnet.safetensors"
        )
        iid_weight = float(
            st.get("instantid_weight", conf.get("instantid_weight", 0.8))
        )
        provider = (
            st.get("instantid_provider")
            or conf.get("instantid_provider")
            or "CUDA"
        )
        meta["instantid"] = True
        meta["instantid_face"] = face_name
        meta["instantid_weight"] = iid_weight
        graph = {
            "1": {
                "class_type": "CheckpointLoaderSimple",
                "inputs": {"ckpt_name": st["ckpt"]},
            },
            "10": {
                "class_type": "InstantIDModelLoader",
                "inputs": {"instantid_file": iid_file},
            },
            "11": {
                "class_type": "InstantIDFaceAnalysis",
                "inputs": {"provider": provider},
            },
            "12": {
                "class_type": "ControlNetLoader",
                "inputs": {"control_net_name": cn_file},
            },
            "13": {
                "class_type": "LoadImage",
                "inputs": {"image": face_name},
            },
            "6": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": pos, "clip": ["1", 1]},
            },
            "7": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": neg, "clip": ["1", 1]},
            },
            "20": {
                "class_type": "ApplyInstantID",
                "inputs": {
                    "instantid": ["10", 0],
                    "insightface": ["11", 0],
                    "control_net": ["12", 0],
                    "image": ["13", 0],
                    "model": ["1", 0],
                    "positive": ["6", 0],
                    "negative": ["7", 0],
                    "weight": iid_weight,
                    "start_at": 0.0,
                    "end_at": 1.0,
                },
            },
            "5": {
                "class_type": "EmptyLatentImage",
                "inputs": {"width": w, "height": h, "batch_size": 1},
            },
            "3": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": sd,
                    "steps": n_steps,
                    "cfg": cfg_scale,
                    "sampler_name": sampler,
                    "scheduler": scheduler,
                    "denoise": 1.0,
                    "model": ["20", 0],
                    "positive": ["20", 1],
                    "negative": ["20", 2],
                    "latent_image": ["5", 0],
                },
            },
            "8": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["3", 0], "vae": ["1", 2]},
            },
        }
        finalize_image_save(
            graph,
            image_node="8",
            style_id=style_id,
            prefix=prefix,
            upscale=upscale,
        )
        return graph, meta

    # plain SDXL
    graph = {
        "1": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": st["ckpt"]},
        },
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": pos, "clip": ["1", 1]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": neg, "clip": ["1", 1]},
        },
        "5": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": w, "height": h, "batch_size": 1},
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": sd,
                "steps": n_steps,
                "cfg": cfg_scale,
                "sampler_name": sampler,
                "scheduler": scheduler,
                "denoise": 1.0,
                "model": ["1", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["5", 0],
            },
        },
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["1", 2]},
        },
    }
    clip_ref = ["1", 1]
    clip_skip = int(st.get("clip_skip") or 0)
    if clip_skip:
        graph["12"] = {
            "class_type": "CLIPSetLastLayer",
            "inputs": {
                "clip": clip_ref,
                "stop_at_clip_layer": -abs(clip_skip),
            },
        }
        clip_ref = ["12", 0]
    graph["6"]["inputs"]["clip"] = clip_ref
    graph["7"]["inputs"]["clip"] = clip_ref
    if st.get("freeu", True):
        graph["4"] = {
            "class_type": "FreeU_V2",
            "inputs": {
                "model": ["1", 0],
                "b1": float(st.get("freeu_b1", 1.1)),
                "b2": float(st.get("freeu_b2", 1.2)),
                "s1": float(st.get("freeu_s1", 0.6)),
                "s2": float(st.get("freeu_s2", 0.4)),
            },
        }
        graph["3"]["inputs"]["model"] = ["4", 0]
    finalize_image_save(
        graph,
        image_node="8",
        style_id=style_id,
        prefix=prefix,
        upscale=upscale,
    )
    return graph, meta


def compile_qwen_prompt_legacy(
    user_prompt: str,
    *,
    edit: bool = False,
    ref_count: int = 0,
    identity: str = "",
    identity_ref_count: int | None = None,
    anchor_index: int | None = None,
    anchor_role: str = "visual",
) -> str:
    """Bản GỐC (commit 3610835) — giữ y nguyên. Đo ArcFace trên PC: lock + ref dùng bản này giữ mặt tốt hơn câu ngắn."""
    user = (user_prompt or "").strip()
    ident = (identity or "").strip()
    identity_count = max(0, int(ref_count if identity_ref_count is None else identity_ref_count))
    description = user.replace("<image1>", "the source image")
    if "," in description:
        description = description.replace(",", ";")
    parts: list[str] = []
    if edit:
        parts.extend([
            "Edit <image1>, the source canvas. Preserve its requested scene, pose, framing, and camera perspective unless the user asks to change them.",
            "Make the requested change clearly while keeping the result photorealistic with natural skin.",
        ])
        roles = []
        if identity_count:
            roles.append("<image2> is the primary the character identity reference; take the woman's identity from this image, not the source face")
            if identity_count >= 2:
                roles.append("<image3> is a supporting view of the same woman, used only to clarify her identity")
            if identity_count > 2:
                roles.extend(f"<image{i}> is additional supporting identity evidence" for i in range(4, identity_count + 2))
        if anchor_index is not None:
            if anchor_role == "face_identity":
                roles.append(
                    f"<image{anchor_index}> is the face identity reference; match the person's facial identity and key facial features from this image only. Keep the source person's body, pose, clothing, framing, and scene from <image1>; do not copy the reference pose or background"
                )
            else:
                roles.append(
                    f"<image{anchor_index}> is an additional visual anchor for pose, clothing, lighting, and environment; use it for those visual aspects, not to replace the source subject's identity"
                )
        elif ref_count and not identity_count:
            roles.append("<image2> is an additional visual anchor; use it for pose, clothing, lighting, and environment, not to replace the source subject's identity")
        if roles:
            parts.append(("Identity roles: " if anchor_index is None else "Reference roles: ") + "; ".join(roles) + ".")
        if identity_count:
            parts.append("Do not blend or average the source person's face with the identity references.")
    else:
        parts.append("Create a realistic photograph with natural skin and coherent anatomy.")
        roles = []
        if identity_count:
            roles.append("<image1> is the primary the character identity reference")
            if identity_count >= 2:
                roles.append("<image2> is a supporting view of the same woman from a slightly different angle")
            if identity_count > 2:
                roles.extend(f"<image{i}> is additional supporting identity evidence" for i in range(3, identity_count + 1))
        if anchor_index is not None:
            roles.append(
                f"<image{anchor_index}> is a visual anchor for pose, clothing, lighting, and environment; use it for those aspects, not as an identity reference"
            )
        if roles:
            parts.append(("Identity roles: " if anchor_index is None else "Reference roles: ") + "; ".join(roles) + ".")
        if identity_count:
            parts.append("Preserve one consistent recognizable person across the requested camera angle and expression.")
    if ident:
        parts.append(f"Keep the character's identity anchored to the designated reference images. Minimal consistent cues: {ident}.")
    if description:
        parts.append(f"User's requested scene and changes: {description}.")
    else:
        parts.append("Keep the scene readable and make no unnecessary changes.")
    return " ".join(parts)


QWEN_IDENTITY_CLAUSE = "identical face shape, eyes, nose, lips, jawline, skin tone and hairstyle"


def _qwen_image_list(indices: list[int]) -> str:
    tags = [f"<image{i}>" for i in indices]
    if len(tags) <= 1:
        return "".join(tags)
    return ", ".join(tags[:-1]) + " and " + tags[-1]


def compile_qwen_prompt(
    user_prompt: str,
    *,
    edit: bool = False,
    ref_count: int = 0,
    identity: str = "",
    identity_ref_count: int | None = None,
    anchor_index: int | None = None,
    anchor_role: str = "visual",
    edit_mode: str = "vae",
    neutral_name: bool = False,
) -> str:
    """Prompt Qwen gọn: câu danh tính NGẮN đặt đầu (cfg=1 nên negative vô hiệu), rồi yêu cầu user.

    txt2img: ref danh tính bắt đầu từ <image1>. Img2Img: <image1> là ảnh nguồn, ref từ <image2>.
    Có ≥1 ref mặt → không chèn mô tả ngũ quan bằng chữ (identity text chỉ dùng khi KHÔNG có ref).
    """
    user = (user_prompt or "").strip()
    ident = (identity or "").strip()
    identity_count = max(0, int(ref_count if identity_ref_count is None else identity_ref_count))
    first = 2 if edit else 1
    id_indices = list(range(first, first + identity_count))
    if anchor_index is not None and anchor_role == "face_identity":
        id_indices.append(int(anchor_index))
    parts: list[str] = []
    if id_indices:
        parts.append(
            f"The person is exactly the person from {_qwen_image_list(id_indices)}: {QWEN_IDENTITY_CLAUSE}."
        )
    elif ident:
        parts.append(ident.rstrip(". ") + ".")
    if edit:
        if str(edit_mode or "vae").lower() == "native":
            parts.append("Edit <image1>.")
        else:
            parts.append("Edit <image1>: keep the composition, pose and background of <image1>.")
    if anchor_index is not None and anchor_role != "face_identity":
        parts.append(
            f"Use <image{int(anchor_index)}> only for pose, clothing, lighting and environment, not for the face."
        )
    if user:
        parts.append(user)
    elif not edit:
        parts.append("Natural realistic photo.")
    return " ".join(parts)


def wrap_qwen_i2i_prompt(
    user_prompt: str,
    *,
    identity: str = "",
    ref_count: int = 0,
    identity_ref_count: int | None = None,
    anchor_index: int | None = None,
    anchor_role: str = "visual",
    edit_mode: str = "vae",
    neutral_name: bool = False,
) -> str:
    """Compatibility wrapper for Qwen edit (Img2Img)."""
    return compile_qwen_prompt(
        user_prompt, edit=True, identity=identity, ref_count=ref_count,
        identity_ref_count=identity_ref_count, anchor_index=anchor_index,
        anchor_role=anchor_role, edit_mode=edit_mode, neutral_name=neutral_name,
    )


def qwen_short_identity_mode(face_ref_file: str | None, identity_refs: list, identity_locked: bool) -> bool:
    """Câu danh tính ngắn CHỈ khi có ảnh mặt tải lên, hoặc có ref mà không khoá nhân vật.

    Khoá nhân vật (không ảnh mặt) → prompt cũ (compile_qwen_prompt_legacy + Ollama rewrite):
    đo ArcFace trên PC 09/10: cũ 0.36 vs câu ngắn 0.31.
    """
    if face_ref_file:
        return True
    return bool(identity_refs) and not identity_locked


def build_img2img_workflow(
    *,
    style_id: str,
    prompt: str,
    negative: str | None,
    seed: int,
    steps: int | None,
    denoise: float,
    source_image: str,
    upscale: bool = False,
    identity_prompt: str | None = None,
    face_ref_images: list[str] | None = None,
    qwen_edit_mode: str | None = None,
    qwen_anchor_file: str | None = None,
    face_ref_file: str | None = None,
    warnings: list[str] | None = None,
    qwen_identity_locked: bool = False,
    face_swap: bool = True,
) -> tuple[dict, dict]:
    """Img2Img trực tiếp: ảnh nguồn đi vào VAEEncode thuần DiT của Qwen, bảo toàn trọn vẹn chất da thật."""
    st = styles().get(style_id) or {}
    engine = (st.get("engine") or "").strip()

    # Qwen Image 2.1 img2img: bám nguồn qua VAEEncode + bảo toàn texture da thật của Qwen.
    # Ghép mặt sau cùng bằng ReActor + HyperSwap (không restore → không bệt nhựa như inswapper+codeformer).
    if engine == "qwen_image21":
        edit_mode = str(qwen_edit_mode or st.get("qwen_edit_mode") or "vae").strip().lower()
        if edit_mode not in {"native", "vae", "legacy_vae"}:
            edit_mode = "vae"
        style_neg = (st.get("negative") or "").strip()
        user_neg = (negative or "").strip() if negative is not None else ""
        neg = deduplicate_prompt_tags(", ".join(p for p in (style_neg, user_neg) if p))
        n_steps = int(steps or st.get("steps", 30))
        cfg_scale = float(st.get("cfg", 1.0))
        sampler = st.get("sampler", "euler")
        scheduler = st.get("scheduler", "simple")
        preset_name = str(st.get("qwen_quality_preset") or "standard").strip().lower()
        preset = (st.get("qwen_presets") or {}).get(preset_name) or {}
        if steps is None:
            n_steps = int(preset.get("steps", n_steps))
        cfg_scale = float(preset.get("cfg", cfg_scale))
        sampler = preset.get("sampler", sampler)
        scheduler = preset.get("scheduler", scheduler)
        resolution = int(st.get("resolution") or 1024)
        conf = cfg()
        prefix = conf.get("output_prefix", "prompt_studio")
        sd = int(seed) if seed is not None and int(seed) >= 0 else random.randint(1, 2**31 - 1)
        # Tôn trọng denoise của người dùng (chế độ vae); native luôn 1.0.
        d = max(0.05, min(float(denoise), 1.0))
        target_w = int(st.get("width") or 1024)
        target_h = int(st.get("height") or 1024)
        max_dim = max(target_w, target_h, 1280)
        ref_pairs = stage_qwen_ref_files_detailed(face_ref_images, warnings)
        if face_ref_file:
            ref_pairs = [("face_ref", face_ref_file)] + ref_pairs
        ref_limit = QWEN_REF_MAX - 1 - (1 if qwen_anchor_file else 0)
        ref_pairs = ref_pairs[:max(0, ref_limit)]
        identity_refs = [staged for _, staged in ref_pairs]
        face_staged = identity_refs + ([qwen_anchor_file] if qwen_anchor_file else [])
        anchor_index = 2 + len(identity_refs) if qwen_anchor_file else None
        anchor_role = "visual"  # vai trò "face_identity" đã bỏ 06/12/2026
        short_identity = qwen_short_identity_mode(face_ref_file, identity_refs, qwen_identity_locked)
        if short_identity:
            edit_prompt = wrap_qwen_i2i_prompt(
                strip_photoreal_face_text(prompt) if identity_refs else prompt,
                identity="" if identity_refs else (identity_prompt or "").strip(),
                ref_count=len(face_staged),
                identity_ref_count=len(identity_refs),
                anchor_index=anchor_index,
                anchor_role=anchor_role,
                edit_mode=edit_mode,
                neutral_name=bool(face_ref_file),
            )
        else:
            edit_prompt = compile_qwen_prompt_legacy(
                prompt,
                edit=True,
                identity=(identity_prompt or "").strip(),
                ref_count=len(face_staged),
                identity_ref_count=len(identity_refs),
                anchor_index=anchor_index,
                anchor_role=anchor_role,
            )
        graph = {
            "1": {
                "class_type": (st.get("qwen_loader") or "UnetLoaderGGUF"),
                "inputs": {"unet_name": st["unet"], **({"weight_dtype": "default"} if (st.get("qwen_loader") or "UnetLoaderGGUF") == "UNETLoader" else {})},
            },
            "2": {
                "class_type": "CLIPLoader",
                "inputs": {
                    "clip_name": st["clip"],
                    "type": "qwen_image",
                    "device": "default",
                },
            },
            "3": {
                "class_type": "VAELoader",
                "inputs": {"vae_name": st["vae"]},
            },
            "4": {
                "class_type": "QwenImage21Cache",
                "inputs": {
                    "model": ["1", 0],
                    "device": "auto",
                    "dtype": "default",
                },
            },
            "80": {"class_type": "LoadImage", "inputs": {"image": source_image}},
            "80s": {
                "class_type": "ImageScaleToMaxDimension",
                "inputs": {"image": ["80", 0], "upscale_method": "lanczos", "largest_size": max_dim},
            },
            "81": {
                "class_type": "VAEEncode",
                "inputs": {"pixels": ["80s", 0], "vae": ["3", 0]},
            },
            "5": {
                "class_type": "TextEncodeQwenImage21",
                "inputs": {
                    "clip": ["2", 0],
                    "prompt": edit_prompt,
                    "negative_prompt": neg,
                    "vae": ["3", 0],
                    "resolution": resolution if edit_mode == "native" else 0,
                    "images": {"image_1": ["80s", 0]},
                },
            },
            "6": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": sd,
                    "steps": n_steps,
                    "cfg": cfg_scale,
                    "sampler_name": sampler,
                    "scheduler": scheduler,
                    "denoise": 1.0 if edit_mode == "native" else d,
                    "model": ["4", 0],
                    "positive": ["5", 0],
                    "negative": ["5", 1],
                    "latent_image": ["5", 2] if edit_mode == "native" else ["81", 0],
                },
            },
            "7": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["6", 0], "vae": ["3", 0]},
            },
        }
        attach_qwen_loras(graph, st)
        if face_staged:
            attach_qwen_images(graph, te_node="5", filenames=face_staged, start_index=2)
        swap_meta: dict = {}
        save_from = maybe_attach_face_swap(graph, swap_meta, image_node="7", ref_pairs=ref_pairs, enabled=face_swap)

        finalize_image_save(
            graph,
            image_node=save_from,
            style_id=style_id,
            prefix=prefix,
            upscale=upscale,
        )
        meta = {
            "style_id": style_id,
            "style_label": st.get("label", style_id),
            "seed": sd,
            "width": target_w,
            "height": target_h,
            "steps": n_steps,
            "positive": edit_prompt,
            "negative": neg,
            "engine": "qwen_image21",
            "upscale": bool(upscale),
            "instantid": False,
            "img2img": True,
            "qwen_edit": True,
            "qwen_edit_mode": edit_mode,
            "qwen_prompt_mode": "short_identity" if short_identity else "legacy",
            "qwen_native_i2i": edit_mode == "native",
            "qwen_vae_i2i": edit_mode in {"vae", "legacy_vae"},
            "source_image": source_image,
            "denoise": 1.0 if edit_mode == "native" else d,
            "denoise_requested": d,
            "resolution": resolution,
            "i2i_cfg": cfg_scale,
            "qwen_refs": face_staged,
            "used_refs": [orig for orig, _ in ref_pairs],
            "qwen_anchor_ref": qwen_anchor_file or "",
            "qwen_anchor_role": anchor_role if qwen_anchor_file else "",
            "qwen_quality_preset": preset_name,
            "reactor": bool(swap_meta.get("face_swap")),
            "face_swap": swap_meta.get("face_swap"),
        }
        return graph, meta

    graph, meta = build_workflow(
        style_id=style_id, prompt=prompt, negative=negative,
        width=None, height=None, seed=seed, steps=steps,
        upscale=upscale, instantid=False, disable_instantid=True,
        force_engine="sdxl" if st.get("engine") == "sdxl_instantid" else None,
        disable_anima_2pass=True,
    )

    engine = meta.get("engine")
    if engine == "anima":
        latent_id, sampler_id, vae_ref = "8", "9", ["7", 0]
    elif engine == "sdxl_lora":
        latent_id, sampler_id, vae_ref = "5", "3", ["1", 2]
    else:
        latent_id, sampler_id, vae_ref = "5", "3", ["1", 2]

    target_w = int(st.get("width") or 720)
    target_h = int(st.get("height") or 1280)
    max_dim = max(target_w, target_h, 1280)

    graph["80"] = {"class_type": "LoadImage", "inputs": {"image": source_image}}
    graph["80s"] = {
        "class_type": "ImageScaleToMaxDimension",
        "inputs": {
            "image": ["80", 0],
            "upscale_method": "lanczos",
            "largest_size": max_dim,
        },
    }
    graph["81"] = {
        "class_type": "VAEEncode",
        "inputs": {"pixels": ["80s", 0], "vae": vae_ref},
    }
    graph[sampler_id]["inputs"] = graph[sampler_id]["inputs"].copy()
    graph[sampler_id]["inputs"]["latent_image"] = ["81", 0]
    d = max(0.05, min(float(denoise), 1.0))
    graph[sampler_id]["inputs"]["denoise"] = d
    # Anima Turbo txt2img CFG ~1.5: img2img lúc đó prompt gần như thua pixel nguồn.
    # Đổi áo/hành động cần CFG cao hơn khi denoise đã đẩy mạnh.
    if engine == "anima" and d >= 0.62:
        graph[sampler_id]["inputs"]["cfg"] = max(
            float(graph[sampler_id]["inputs"].get("cfg") or 1.5),
            3.5,
        )
        graph[sampler_id]["inputs"]["steps"] = max(
            int(graph[sampler_id]["inputs"].get("steps") or 15),
            20,
        )
    configured_sampler = cfg().get("i2i_sampler")
    if configured_sampler:
        graph[sampler_id]["inputs"]["sampler_name"] = str(configured_sampler).strip()
    meta["img2img"] = True
    meta["source_image"] = source_image
    meta["denoise"] = d
    meta["i2i_cfg"] = graph[sampler_id]["inputs"].get("cfg")
    meta["instantid"] = False
    return graph, meta


def queue_and_wait(graph: dict, timeout_s: int = 900) -> dict:
    client_id = str(uuid.uuid4())
    res = comfy("/prompt", method="POST", data={"prompt": graph, "client_id": client_id})
    prompt_id = res["prompt_id"]
    t0 = time.time()
    while True:
        hist = comfy(f"/history/{prompt_id}", timeout=30)
        if prompt_id in hist:
            job = hist[prompt_id]
            status = job.get("status", {})
            if status.get("status_str") == "error":
                msgs = status.get("messages") or []
                for item in msgs:
                    if isinstance(item, (list, tuple)) and len(item) == 2 and item[0] == "execution_error" and isinstance(item[1], dict):
                        info = item[1]
                        raise RuntimeError(
                            f"ComfyUI lỗi khi chạy node {info.get('node_id')} ({info.get('node_type')}): "
                            f"{_short(info.get('exception_message'), 300)}"
                        )
                raise RuntimeError(f"ComfyUI lỗi: {msgs}")
            return job
        if time.time() - t0 > timeout_s:
            raise TimeoutError("Chờ ComfyUI quá lâu")
        time.sleep(1.2)


def save_job_images(job: dict, meta: dict, final_name: str | None = None) -> list[dict]:
    saved = []
    outputs = job.get("outputs") or {}
    for node_out in outputs.values():
        for img in node_out.get("images") or []:
            q = urllib.parse.urlencode(
                {
                    "filename": img["filename"],
                    "subfolder": img.get("subfolder", ""),
                    "type": img.get("type", "output"),
                }
            )
            raw = None
            for _attempt in range(4):
                try:
                    raw = comfy(f"/view?{q}", timeout=120)
                    if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
                        break
                except Exception:
                    pass
                time.sleep(0.4)

            # Fallback đọc trực tiếp từ thư mục output của ComfyUI nếu cùng máy
            if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
                for cand in (
                    (COMFY_DIR / "output") / img.get("subfolder", "") / img["filename"],
                    ROOT.parent / "ComfyUI" / "output" / img.get("subfolder", "") / img["filename"],
                ):
                    if cand.is_file():
                        try:
                            raw = cand.read_bytes()
                            break
                        except Exception:
                            pass

            if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
                continue
            stamp = time.strftime("%Y%m%d_%H%M%S")
            name = f"{stamp}_{meta['style_id']}_{meta['seed']}_{img['filename']}"
            if final_name and not saved:
                # Tên theo yêu cầu (vd. <ảnh gốc>_lamdep.png); không ghi đè file có sẵn.
                ext = Path(img["filename"]).suffix or ".png"
                name = f"{final_name}{ext}"
                n_dup = 2
                while (OUT_DIR / name).exists() or (OUT_DIR / (name + ".json")).exists():
                    name = f"{final_name}{n_dup}{ext}"
                    n_dup += 1
            dest = OUT_DIR / name
            dest.write_bytes(raw)
            meta_path = dest.with_suffix(dest.suffix + ".json")
            save_json(meta_path, {**meta, "filename": name, "comfy_file": img})
            saved.append(
                {
                    "filename": name,
                    "url": f"/output/{urllib.parse.quote(name)}",
                    "seed": meta["seed"],
                    "style_id": meta["style_id"],
                    "style_label": meta["style_label"],
                    "positive": meta["positive"],
                    "prompt_en": meta.get("prompt_en", ""),
                    "prompt_vi": meta.get("prompt_vi", ""),
                    "prompt_vi_translated": meta.get("prompt_vi_translated", ""),
                    "prompt_merged": meta.get("prompt_merged", ""),
                    "prompt_provenance": meta.get("prompt_provenance"),
                    "prompt_encoder_inputs": meta.get("prompt_encoder_inputs", []),
                    "face_swap": meta.get("face_swap"),
                    "favorite": False,
                    "kind": "image",
                    "upscale": bool(meta.get("upscale", False)),
                    "upscale_source": meta.get("upscale_source", ""),
                    "beautify_source": meta.get("beautify_source", ""),
                    "mtime": int(time.time()),
                }
            )
    return saved


def extract_prompt_encoder_inputs(graph: dict) -> list[dict]:
    """Read literal text fields from an already-built graph without changing it."""
    found: list[dict] = []
    if not isinstance(graph, dict):
        return found
    for node_id, node in graph.items():
        if not isinstance(node, dict):
            continue
        class_type = str(node.get("class_type") or "")
        lowered_class = class_type.lower()
        if "text" not in lowered_class or "encode" not in lowered_class:
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for input_name in ("text", "prompt", "negative_prompt"):
            value = inputs.get(input_name)
            if isinstance(value, str):
                found.append(
                    {
                        "node_id": str(node_id),
                        "class_type": class_type,
                        "input": input_name,
                        "text": value,
                    }
                )
    return found


def validate_prompt_provenance(
    value: object,
    submitted_prompt: str,
    style_id: str,
    lock_character: bool,
    lock_nam: bool,
) -> dict | None:
    """Accept additive UI provenance only when it matches this submitted operation."""
    if not isinstance(value, dict) or value.get("version") != 1:
        return None
    text_keys = (
        "original_base_prompt", "addition_vi", "translated_addition",
        "merged_result", "translator_model",
    )
    if any(not isinstance(value.get(key), str) for key in text_keys):
        return None
    snapshot = value.get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    if not isinstance(snapshot.get("style_id"), str):
        return None
    if type(snapshot.get("lock_character")) is not bool or type(snapshot.get("lock_nam")) is not bool:
        return None
    if not value["addition_vi"].strip() or not value["translated_addition"].strip() or not value["translator_model"].strip():
        return None
    if value["merged_result"] != submitted_prompt:
        return None
    if snapshot["style_id"] != style_id:
        return None
    if snapshot["lock_character"] != bool(lock_character) or snapshot["lock_nam"] != bool(lock_nam):
        return None
    return {
        "version": 1,
        "original_base_prompt": value["original_base_prompt"],
        "addition_vi": value["addition_vi"],
        "translated_addition": value["translated_addition"],
        "merged_result": value["merged_result"],
        "translator_model": value["translator_model"],
        "snapshot": {
            "style_id": snapshot["style_id"],
            "lock_character": snapshot["lock_character"],
            "lock_nam": snapshot["lock_nam"],
        },
    }


def read_png_text_chunks(data: bytes) -> dict[str, str]:
    """Đọc tEXt / iTXt / zTXt từ PNG (prompt A1111 / Comfy thường nằm đây)."""
    out: dict[str, str] = {}
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return out
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos = pos + 12 + length
        if ctype == b"IEND":
            break
        try:
            if ctype == b"tEXt":
                key, _, val = chunk.partition(b"\x00")
                out[key.decode("latin-1")] = val.decode("utf-8", errors="replace")
            elif ctype == b"zTXt":
                key, _, rest = chunk.partition(b"\x00")
                # compression method byte then zlib
                if rest and rest[0] == 0:
                    out[key.decode("latin-1")] = zlib.decompress(rest[1:]).decode(
                        "utf-8", errors="replace"
                    )
            elif ctype == b"iTXt":
                key, _, rest = chunk.partition(b"\x00")
                # compression flag, method, lang, translated key, text
                if len(rest) >= 2:
                    comp = rest[0]
                    rest2 = rest[2:]
                    _, _, rest2 = rest2.partition(b"\x00")  # lang
                    _, _, text = rest2.partition(b"\x00")  # translated
                    if comp == 1:
                        text = zlib.decompress(text)
                    out[key.decode("utf-8", errors="replace")] = text.decode(
                        "utf-8", errors="replace"
                    )
        except Exception:
            continue
    return out


def extract_prompt_from_png(data: bytes) -> dict:
    chunks = read_png_text_chunks(data)
    prompt = ""
    negative = ""
    source = "none"
    if "parameters" in chunks:
        source = "a1111"
        params = chunks["parameters"]
        parts = params.split("Negative prompt:", 1)
        prompt = parts[0].strip()
        if len(parts) > 1:
            neg_and_rest = parts[1]
            neg_parts = re.split(r"\nSteps:|\nSize:|\nSeed:", neg_and_rest, maxsplit=1)
            negative = neg_parts[0].strip()
    elif "prompt" in chunks:
        source = "comfy_prompt_json"
        try:
            pj = json.loads(chunks["prompt"])
            texts = []
            for node in pj.values() if isinstance(pj, dict) else []:
                if not isinstance(node, dict):
                    continue
                if node.get("class_type") == "CLIPTextEncode":
                    t = (node.get("inputs") or {}).get("text")
                    if isinstance(t, str) and t.strip():
                        texts.append(t.strip())
            if texts:
                prompt = texts[0]
                if len(texts) > 1:
                    negative = texts[1]
        except Exception:
            prompt = chunks["prompt"][:2000]
    elif "Comment" in chunks:
        source = "comment"
        prompt = chunks["Comment"]
    elif "Description" in chunks:
        source = "description"
        prompt = chunks["Description"]
    return {
        "prompt": prompt,
        "negative": negative,
        "source": source,
        "raw_keys": list(chunks.keys()),
    }


VISION_PROMPT = (
    "Perform a comprehensive visual inventory and convert this image into an exhaustive "
    "English image-generation prompt for Stable Diffusion / ComfyUI / Anima. Take time "
    "to inspect the whole frame and do not give a short generic caption. Cover every "
    "visible subject and their relative position; apparent adult age range and identity "
    "cues; face shape, expression, gaze, makeup, skin tone and texture; hair color, "
    "length and styling; body shape and proportions; every garment, "
    "fabric, fit, transparency, seams and accessories; exact pose, posture, limb and "
    "finger placement, interaction between people and objects; foreground, midground and "
    "background; architecture, furniture, props, readable signs only if truly visible; "
    "location, time, weather and atmosphere; color palette; key/fill/rim light direction, "
    "hardness, shadows and reflections; composition, symmetry, framing, crop, camera "
    "height and viewpoint, lens, perspective, depth of field, focus and bokeh; medium, "
    "photographic or art style, texture, grain, resolution and image quality. Do not invent anything that is "
    "not visible and do not invent text or logos. Output only one long paragraph of "
    "detailed comma-separated English phrases, no markdown, no preamble and no Vietnamese."
)

VISION_DETAIL_PROMPTS = [
    VISION_PROMPT,
    (
        "Inspect the same image again with an exhaustive subject-detail pass. List every visible adult subject, "
        "their relative positions, face/expression/gaze, hair, skin, body proportions, exact pose and limb/hand/"
        "finger placement, clothing, fabric, transparency, accessories, contact and interaction. "
        "Do not infer or duplicate gender from hair, clothing or pose; identify an adult man or woman only when "
        "the visible evidence supports it, otherwise say adult person. Preserve the exact subject count. "
        "Do not invent unseen details. Output "
        "only additional detailed English comma-separated prompt phrases, no markdown, no preamble."
    ),
    (
        "Inspect the same image again with a production-detail pass. List the complete foreground, midground and "
        "background, architecture, props, surfaces, weather, atmosphere, color palette, light sources and shadows, "
        "composition, crop, symmetry, perspective, camera height/viewpoint, lens, depth of field, focus, bokeh, "
        "style, texture, grain and image quality. Mention only what is visibly supported. Output only additional "
        "detailed English comma-separated prompt phrases, no markdown, no preamble."
    ),
]


def vision_caption_ollama(image_bytes: bytes) -> str:
    conf = cfg()
    if not ollama_ok():
        raise RuntimeError("Ollama chưa chạy. Bật Ollama rồi thử lại.")
    base = conf.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
    model = conf.get("ollama_vision_model", "qwen3.5:4b")
    b64 = base64.b64encode(image_bytes).decode("ascii")
    try:
        pass_count = max(1, min(int(conf.get("vision_passes", 3)), len(VISION_DETAIL_PROMPTS)))
    except (TypeError, ValueError):
        pass_count = 3
    results = []
    for instruction in VISION_DETAIL_PROMPTS[:pass_count]:
        payload = {
            "model": model,
            "stream": False,
            "think": False,
            "options": {"temperature": 0.12, "num_predict": 500},
            "messages": [{"role": "user", "content": instruction, "images": [b64]}],
        }
        req = urllib.request.Request(
            base + "/api/chat",
            data=json.dumps(ollama_tune(payload)).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=300) as r:
            data = json.loads(r.read().decode("utf-8"))
        out = ((data.get("message") or {}).get("content") or "").strip()
        out = re.sub(r"^```(?:\w+)?\s*", "", out)
        out = re.sub(r"\s*```$", "", out)
        out = out.strip().strip('"').strip("'")
        if out:
            results.append(out)
    if not results:
        raise RuntimeError(f"Ollama vision ({model}) trả về rỗng")
    return ", ".join(results)


def vision_caption_xai(image_bytes: bytes, mime: str = "image/png") -> str:
    conf = cfg()
    key = (conf.get("xai_api_key") or os.environ.get("XAI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("Chưa có XAI_API_KEY trong config.json")
    b64 = base64.b64encode(image_bytes).decode("ascii")
    payload = {
        "model": conf.get("xai_vision_model", "grok-2-vision-1212"),
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": VISION_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    },
                ],
            }
        ],
        "temperature": 0.2,
    }
    url = conf.get("xai_base_url", "https://api.x.ai/v1").rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"].strip()


def vision_caption(image_bytes: bytes, mime: str = "image/png") -> tuple[str, str]:
    """Trả (prompt, provider). Ưu tiên Ollama local; XAI chỉ khi cấu hình / fallback."""
    conf = cfg()
    provider = (conf.get("vision_provider") or "ollama").strip().lower()
    errors: list[str] = []

    order = ["ollama", "xai"] if provider != "xai" else ["xai", "ollama"]
    # nếu chọn ollama-only thì không đụng XAI
    if provider in ("ollama", "local"):
        order = ["ollama"]
    elif provider == "xai":
        order = ["xai"]
    elif provider == "auto":
        order = ["ollama", "xai"]

    for name in order:
        try:
            if name == "ollama":
                return vision_caption_ollama(image_bytes), "ollama"
            if name == "xai":
                return vision_caption_xai(image_bytes, mime=mime), "xai"
        except Exception as e:
            errors.append(f"{name}: {e}")
    raise RuntimeError(" | ".join(errors) if errors else "Không đọc được ảnh")


def list_recent(limit: int = 80) -> list[dict]:
    files = list(OUT_DIR.glob("*.png")) + list(OUT_DIR.glob("*.jpg")) + list(OUT_DIR.glob("*.webp"))
    if CLIPS_DIR.exists():
        files.extend(CLIPS_DIR.glob("*.mp4"))
        files.extend(CLIPS_DIR.glob("*.webm"))
    files = sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)
    items = []
    for p in files[:limit]:
        is_vid = p.suffix.lower() in (".mp4", ".webm", ".mkv")
        meta = {}
        mp = Path(str(p) + ".json")
        if mp.exists():
            try:
                meta = load_json(mp)
            except Exception:
                meta = {}
        rel_url = f"clips/{p.name}" if p.parent == CLIPS_DIR else p.name
        items.append(
            {
                "filename": p.name,
                "url": f"/output/{urllib.parse.quote(rel_url)}",
                "kind": "video" if is_vid else "image",
                "seed": meta.get("seed"),
                "style_id": meta.get("style_id"),
                "style_label": meta.get("style_label"),
                "positive": meta.get("positive"),
                "prompt_en": meta.get("prompt_en", ""),
                "prompt_vi": meta.get("prompt_vi", ""),
                "prompt_vi_translated": meta.get("prompt_vi_translated", ""),
                "prompt_merged": meta.get("prompt_merged", ""),
                "prompt_provenance": meta.get("prompt_provenance"),
                "prompt_encoder_inputs": meta.get("prompt_encoder_inputs", []),
                "face_swap": meta.get("face_swap"),
                "source_prompt": meta.get("source_prompt", ""),
                "negative": meta.get("negative", ""),
                "character_id": meta.get("character_id", ""),
                "upscale": bool(meta.get("upscale", False)),
                "upscale_source": meta.get("upscale_source", ""),
                "beautify_source": meta.get("beautify_source", ""),
                "duration_sec": meta.get("duration_sec"),
                "favorite": bool(meta.get("favorite", False)),
                "width": meta.get("width"),
                "height": meta.get("height"),
                "mtime": int(p.stat().st_mtime),
            }
        )
    return items


def resolve_comfy_input_dir() -> Path:
    conf = cfg()
    raw = (conf.get("comfy_input_dir") or "").strip()
    if raw:
        p = Path(raw)
        if p.is_dir():
            return p
        raise RuntimeError(f"comfy_input_dir không tồn tại: {p}")
    for cand in (
        (COMFY_DIR / "input"),
        ROOT.parent / "ComfyUI" / "input",
        Path.home() / "ComfyUI" / "input",
    ):
        if cand.is_dir():
            return cand
    raise RuntimeError(
        "Không tìm thấy thư mục ComfyUI/input. Thêm comfy_input_dir vào config.json."
    )


def stage_image_for_comfy(src: Path) -> str:
    """Copy ảnh studio vào ComfyUI/input, trả tên file LoadImage dùng được."""
    inp = resolve_comfy_input_dir()
    safe = re.sub(r"[^\w.\-]+", "_", src.name)
    name = f"cps_up_{int(time.time())}_{safe}"
    dest = inp / name
    shutil.copy2(src, dest)
    return name


def stage_base64_image(encoded: str) -> str:
    """Ghi ảnh data URL vào ComfyUI/input để LoadImage dùng trực tiếp."""
    value = str(encoded or "").strip()
    mime = "image/png"
    if "," in value:
        header, value = value.split(",", 1)
        m = re.search(r"data:(image/[\w.+-]+)", header, re.I)
        if m:
            mime = m.group(1).lower()
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception as e:
        raise ValueError(f"Ảnh không hợp lệ: {e}") from e
    if not raw or len(raw) > 50 * 1024 * 1024:
        raise ValueError("Ảnh rỗng hoặc vượt giới hạn 50MB")
    suffix = ".jpg" if "jpeg" in mime or "jpg" in mime else ".webp" if "webp" in mime else ".png"
    tmp = OUT_DIR / f".cps_i2i_{uuid.uuid4().hex}{suffix}"
    try:
        tmp.write_bytes(raw)
        return stage_image_for_comfy(tmp)
    finally:
        tmp.unlink(missing_ok=True)


def ensure_instantid_face(style: dict | None = None) -> str:
    """Đảm bảo ảnh mặt InstantID nằm trong ComfyUI/input; trả tên LoadImage."""
    conf = cfg()
    st = style or {}
    raw = (st.get("face_ref") or conf.get("instantid_face_ref") or "").strip()
    candidates = []
    if raw:
        candidates.append(Path(raw))
        candidates.append(ROOT / raw)
    src = next((p for p in candidates if p.is_file()), None)
    if src is None:
        raise RuntimeError("Chưa có ảnh mặt InstantID (instantid_face_ref trong config/style).")
    inp = resolve_comfy_input_dir()
    dest_name = "instantid_face_ref.png"
    dest = inp / dest_name
    if (not dest.exists()) or dest.stat().st_mtime < src.stat().st_mtime or dest.stat().st_size != src.stat().st_size:
        shutil.copy2(src, dest)
    return dest_name




def list_qwen_default_refs() -> list[dict]:
    """Ảnh tham chiếu danh tính đã bỏ 06/12/2026."""
    return []
    QWEN_REFS_DIR.mkdir(parents=True, exist_ok=True)
    items: list[dict] = []
    files = sorted(QWEN_REFS_DIR.glob("*.png")) + sorted(QWEN_REFS_DIR.glob("*.jpg"))
    identity_profile = (characters().get("main_character") or {}).get("qwen_identity_profile") or {}
    selected_defaults = {identity_profile.get("primary_ref"), identity_profile.get("support_ref")}
    for i, src in enumerate(files[:QWEN_REF_MAX], start=1):
        label = src.stem.split("_", 1)[-1].replace("_", " ")
        items.append(
            {
                "id": f"la{i:02d}",
                "label": label,
                "file": src.name,
                "url": f"/refs/qwen_refs/{urllib.parse.quote(src.name)}",
                "enabled": src.name in selected_defaults,
                "index": i,
            }
        )
    return items


def qwen_character_profile() -> dict:
    """Canonical Qwen identity profile; isolated from shared Anima character locking."""
    char = characters().get("main_character") or {}
    profile = char.get("qwen_identity_profile") or {}
    return {
        "primary_ref": str(profile.get("primary_ref") or "02_gentle.png"),
        "support_ref": str(profile.get("support_ref") or "10_threequarter.png"),
        "minimal_text": str(profile.get("minimal_text") or "the person"),
    }


def qwen_character_refs() -> list[str]:
    profile = qwen_character_profile()
    return [profile["primary_ref"], profile["support_ref"]]


_REF_NAME_RE = re.compile(r"^[\w][\w .\-]{0,150}\.(?:png|jpe?g|webp)$", re.I)


def validate_ref_name(name: object) -> str:
    """Tên file ref hợp lệ: chỉ basename, không '..', không đường dẫn, đuôi ảnh."""
    if not isinstance(name, str):
        raise ValueError("ref_images chỉ nhận tên file dạng chuỗi")
    value = name.strip()
    if (
        not value
        or "/" in value
        or "\\" in value
        or ".." in value
        or ":" in value
        or "\x00" in value
        or not _REF_NAME_RE.match(value)
    ):
        raise ValueError(f"Tên ảnh ref không hợp lệ: {value[:80]!r}")
    return value


def default_qwen_ref_names() -> list[str]:
    """Danh sách ref mặc định cũ (khi client không gửi ref_images): toàn bộ thư mục, tối đa 10."""
    QWEN_REFS_DIR.mkdir(parents=True, exist_ok=True)
    wanted = [p.name for p in sorted(QWEN_REFS_DIR.glob("*.png"))[:QWEN_REF_MAX]]
    wanted += [p.name for p in sorted(QWEN_REFS_DIR.glob("*.jpg"))[: max(0, QWEN_REF_MAX - len(wanted))]]
    return wanted


def stage_qwen_ref_files_detailed(
    ref_names: list[str] | None = None,
    warnings: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Ảnh tham chiếu danh tính đã bỏ 06/12/2026 — không stage ảnh nào."""
    return []
    QWEN_REFS_DIR.mkdir(parents=True, exist_ok=True)
    inp = resolve_comfy_input_dir()
    if ref_names is None:
        wanted = default_qwen_ref_names()
    else:
        wanted = [str(x).strip() for x in ref_names if str(x).strip()]
    staged: list[tuple[str, str]] = []
    for raw_name in wanted[:QWEN_REF_MAX]:
        try:
            name = validate_ref_name(raw_name)
        except ValueError as e:
            if warnings is not None:
                warnings.append(f"{e} — đã bỏ qua")
            continue
        src = QWEN_REFS_DIR / name
        if not src.is_file():
            # Cho phép client gửi tên đã stage sẵn trong Comfy input
            if (inp / name).is_file():
                staged.append((name, name))
            elif warnings is not None:
                warnings.append(f"Không thấy ảnh ref {name} — đã bỏ qua")
            continue
        dest_name = f"qwen_la_{src.name}"
        dest = inp / dest_name
        if (
            (not dest.exists())
            or dest.stat().st_mtime < src.stat().st_mtime
            or dest.stat().st_size != src.stat().st_size
        ):
            shutil.copy2(src, dest)
        staged.append((name, dest_name))
    return staged


def stage_qwen_ref_files(ref_names: list[str] | None = None) -> list[str]:
    """Copy ref từ Studio/refs/qwen_refs → ComfyUI/input (tên ổn định)."""
    return [staged for _, staged in stage_qwen_ref_files_detailed(ref_names)]


def requested_qwen_refs(body: dict) -> list[str] | None:
    """Hợp đồng API: có khoá ref_images (kể cả []) → dùng ĐÚNG danh sách đó; không có/None → mặc định.

    Tên file được validate (chống path traversal) — tên sai → ValueError (HTTP 400).
    """
    if "ref_images" in body:
        value = body.get("ref_images")
    elif "qwen_refs" in body:  # alias cũ
        value = body.get("qwen_refs")
    else:
        return None
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("ref_images phải là danh sách tên file")
    out: list[str] = []
    for x in value:
        if isinstance(x, str) and not x.strip():
            continue
        name = validate_ref_name(x)
        if name not in out:
            out.append(name)
    return out[:QWEN_REF_MAX]


def resolve_qwen_ref_names(
    requested: list[str] | None,
    *,
    style: dict,
    lock_character: bool,
) -> list[str]:
    """Danh sách ref danh tính cho Qwen. Client gửi gì dùng nấy; chỉ khi KHÔNG gửi mới dùng mặc định.

    Mặc định (giữ hành vi cũ, nhưng theo cờ style thay vì so style_id):
    lock the character → 2 ref cố định; style có qwen_disable_default_refs → không ref; còn lại → cả thư mục.
    """
    if requested is not None:
        return list(requested[:QWEN_REF_MAX])
    if lock_character:
        return qwen_character_refs()
    if style.get("qwen_disable_default_refs"):
        return []
    return default_qwen_ref_names()


def stage_face_ref(body: dict) -> str | None:
    """Ảnh mặt tải lên đã bỏ 06/12/2026 — luôn bỏ qua."""
    return None
    raw = body.get("face_ref_base64")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if not isinstance(raw, str):
        raise ValueError("face_ref_base64 phải là data URL ảnh")
    try:
        return stage_base64_image(raw)
    except Exception as e:
        raise ValueError(f"Ảnh khuôn mặt không hợp lệ: {e}") from e


def strip_photoreal_face_text(prompt: str) -> str:
    """Gỡ các cụm mô tả mặt chữ (prompt_photoreal của the character) khỏi prompt khi đã có ảnh ref mặt."""
    char = characters().get("main_character") or {}
    phrases = {
        p.strip().lower()
        for src in (char.get("prompt_photoreal"), char.get("prompt_instantid"))
        for p in str(src or "").split(",")
        if p.strip()
    }
    if not phrases or not prompt:
        return prompt or ""
    kept = [p for p in re.split(r"\s*,\s*", prompt) if p.strip() and p.strip().lower() not in phrases]
    return ", ".join(kept)


def attach_qwen_loras(graph: dict, st: dict, *, loader_node: str = "1", cache_node: str = "4") -> None:
    """Chuỗi LoRA (LoraLoaderModelOnly) giữa bộ nạp DiT Qwen và QwenImage21Cache, theo st["loras"]."""
    model_ref: list = [loader_node, 0]
    for i, lora in enumerate(st.get("loras") or []):
        node_id = f"{loader_node}L{i}"
        graph[node_id] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": model_ref,
                "lora_name": lora["name"],
                "strength_model": float(lora.get("strength", 1.0)),
            },
        }
        model_ref = [node_id, 0]
    graph[cache_node]["inputs"]["model"] = model_ref


def parse_aspect(value: object) -> str | None:
    v = str(value or "").strip().lower()
    return v if v in {"portrait", "square", "landscape"} else None


def aspect_dimensions(style: dict, aspect: str) -> tuple[int, int]:
    """Giữ diện tích pixel của style, bội số 64. portrait = cấu hình dọc hiện tại, landscape = đảo."""
    w0 = int(style.get("width") or 1024)
    h0 = int(style.get("height") or 1024)
    area = float(w0 * h0)
    long_side, short_side = max(w0, h0), min(w0, h0)
    ratio = long_side / short_side if long_side != short_side else 1.5  # style vuông → dọc 2:3

    def r64(x: float) -> int:
        return max(256, int(round(x / 64.0)) * 64)

    if aspect == "square":
        side = r64(area ** 0.5)
        return side, side
    short_px = r64((area / ratio) ** 0.5)
    long_px = r64((area * ratio) ** 0.5)
    if aspect == "landscape":
        return long_px, short_px
    return short_px, long_px


def attach_qwen_images(
    graph: dict,
    *,
    te_node: str,
    filenames: list[str],
    start_index: int = 1,
) -> dict:
    """Gắn LoadImage + images.image_N vào TextEncodeQwenImage21 (tối đa slot 10)."""
    images: dict = {}
    slot = max(1, int(start_index))
    for name in filenames:
        if slot > QWEN_REF_MAX:
            break
        nid = f"qr{slot}"
        graph[nid] = {"class_type": "LoadImage", "inputs": {"image": name}}
        images[f"image_{slot}"] = [nid, 0]
        slot += 1
    if images:
        existing = graph.get(te_node, {}).get("inputs", {}).get("images")
        if isinstance(existing, dict):
            merged = dict(existing)
            merged.update(images)
            graph[te_node]["inputs"]["images"] = merged
        else:
            graph[te_node]["inputs"]["images"] = images
    return images

def build_upscale_workflow(image_name: str) -> dict:
    up_model = cfg().get("upscale_model", "4x-UltraSharp.pth")
    prefix = cfg().get("output_prefix", "prompt_studio")
    return {
        "1": {
            "class_type": "LoadImage",
            "inputs": {"image": image_name},
        },
        "90": {
            "class_type": "UpscaleModelLoader",
            "inputs": {"model_name": up_model},
        },
        "91": {
            "class_type": "ImageUpscaleWithModel",
            "inputs": {
                "upscale_model": ["90", 0],
                "image": ["1", 0],
            },
        },
        "99": {
            "class_type": "SaveImage",
            "inputs": {
                "filename_prefix": f"{prefix}/upscale",
                "images": ["91", 0],
            },
        },
    }


def upscale_existing_file(filename: str) -> dict:
    """Upscale 4× một ảnh đã có trong output studio. Trả {meta, images}."""
    name = Path(filename).name
    src = (OUT_DIR / name).resolve()
    if not str(src).startswith(str(OUT_DIR.resolve())) or not src.is_file():
        raise FileNotFoundError(f"Không tìm thấy ảnh: {name}")

    old_meta: dict = {}
    mp = Path(str(src) + ".json")
    if mp.exists():
        try:
            old_meta = load_json(mp)
        except Exception:
            old_meta = {}

    staged = stage_image_for_comfy(src)
    graph = build_upscale_workflow(staged)
    style_id = str(old_meta.get("style_id") or "upscale")
    meta = {
        **{k: v for k, v in old_meta.items() if k not in ("filename", "comfy_file")},
        "style_id": style_id,
        "style_label": old_meta.get("style_label") or style_id,
        "seed": old_meta.get("seed", 0) if old_meta.get("seed") is not None else 0,
        "positive": old_meta.get("positive") or old_meta.get("prompt_merged") or "",
        "upscale": True,
        "upscale_source": name,
        "engine": old_meta.get("engine") or "upscale_only",
    }
    job = queue_and_wait(graph)
    images = save_job_images(job, meta)
    if not images:
        raise RuntimeError("Upscale xong nhưng không có ảnh output")
    return {"meta": meta, "images": images}


# ---------------------------------------------------------------------------
# Làm đẹp (beautify): phóng 1,5× + sampler nhẹ + FaceDetailer mặt + detailer tay
# ---------------------------------------------------------------------------
BEAUTIFY_DEFAULTS: dict = {
    "beautify_scale": 1.5,            # hệ số phóng so với ảnh gốc
    "beautify_tile_mp": 2.6,          # ảnh lớn hơn ngần này megapixel thì VAE encode/decode theo ô (tiled)
    "beautify_tile_size": 512,
    # Sampler toàn ảnh. Anima Turbo là model chưng cất: ít bước (style refine dùng 4 bước/denoise 0,4) và denoise thấp hơn SDXL
    # (đo 24/10: denoise 0,30 đã đổi ~14/255 điểm ảnh so với ảnh gốc, 0,20 chỉ ~10) → chọn 0,25.
    "beautify_anima_steps": 5,
    "beautify_anima_cfg": 1.0,
    "beautify_anima_denoise": 0.25,
    "beautify_sdxl_denoise": 0.30,    # SDXL: steps/cfg/sampler lấy theo style
    # Detailer (mặt + tay) cho Anima: bước và cfg riêng; SDXL lấy theo style
    "beautify_anima_detail_steps": 6,
    "beautify_anima_detail_cfg": 1.5,
    # Mặt
    "beautify_face_model": "bbox/face_yolov8m.pt",
    "beautify_face_guide": 768,
    "beautify_face_max_size": 1024,
    "beautify_face_denoise": 0.30,
    "beautify_face_denoise_max": 0.38,  # trần cứng để mặt nhân vật không trôi
    "beautify_face_feather": 16,
    "beautify_face_threshold": 0.5,
    "beautify_face_dilation": 10,
    "beautify_face_crop_factor": 3.0,
    "beautify_face_cycles": 1,
    # Tay
    "beautify_hand_enabled": True,
    "beautify_hand_model": "bbox/hand_yolov8s.pt",
    "beautify_hand_guide": 512,
    "beautify_hand_max_size": 768,
    "beautify_hand_denoise": 0.40,
    "beautify_hand_feather": 8,
    "beautify_hand_threshold": 0.4,
    "beautify_hand_dilation": 8,
    "beautify_hand_crop_factor": 3.0,
    "beautify_hand_max_regions": 2,
}
BEAUTIFY_ENGINES = ("anima", "sdxl", "sdxl_lora", "sdxl_instantid")


def bcfg(key: str):
    """Đọc tham số beautify_* từ config.json, thiếu thì dùng mặc định trong code."""
    try:
        conf = cfg()
    except Exception:
        conf = {}
    return conf.get(key, BEAUTIFY_DEFAULTS[key])


def image_dimensions(path: Path) -> tuple[int, int] | None:
    """Đọc kích thước ảnh PNG/JPEG/WEBP không cần PIL. None nếu không đọc được."""
    try:
        with path.open("rb") as f:
            head = f.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                w, h = struct.unpack(">II", head[16:24])
                return int(w), int(h)
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                kind = head[12:16]
                if kind == b"VP8X":
                    return 1 + int.from_bytes(head[24:27], "little"), 1 + int.from_bytes(head[27:30], "little")
                if kind == b"VP8L":
                    b = head[21:25]
                    bits = int.from_bytes(b, "little")
                    return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
                if kind == b"VP8 ":
                    w, h = struct.unpack("<HH", head[26:30])
                    return w & 0x3FFF, h & 0x3FFF
                return None
            if head[:2] == b"\xff\xd8":
                f.seek(2)
                while True:
                    marker = f.read(2)
                    if len(marker) < 2 or marker[0] != 0xFF:
                        return None
                    code = marker[1]
                    if code in (0xD8, 0x01) or 0xD0 <= code <= 0xD7:
                        continue
                    seglen = struct.unpack(">H", f.read(2))[0]
                    if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        data = f.read(5)
                        h, w = struct.unpack(">HH", data[1:5])
                        return int(w), int(h)
                    f.seek(seglen - 2, 1)
    except Exception:
        return None
    return None


def build_beautify_workflow(
    image_name: str,
    old_meta: dict,
    src_size: tuple[int, int] | None,
    *,
    style_override: str | None = None,
    with_hands: bool = True,
) -> tuple[dict, dict]:
    """Graph Làm đẹp: ảnh cũ → 4x-UltraSharp → ImageScale về 1,5× → sampler denoise thấp (cùng model/LoRA/prompt
    của style gốc) → FaceDetailer (mặt) → detailer tay (tối đa N vùng) → SaveImage."""
    all_styles = styles()
    style_id = str(style_override or old_meta.get("style_id") or "").strip()
    if not style_id or style_id not in all_styles:
        raise ValueError(
            f"Không dùng được style “{style_id or '?'}” của ảnh này (đã bị xoá hoặc ảnh thiếu metadata). "
            "Gửi kèm style_id khác để làm đẹp."
        )
    st = all_styles[style_id]
    engine = (st.get("engine") or "sdxl").strip()
    if engine not in BEAUTIFY_ENGINES:
        raise ValueError(f"Làm đẹp chưa hỗ trợ style này (engine {engine}). Hiện chỉ Anima và SDXL.")
    pos = str(old_meta.get("positive") or old_meta.get("prompt_merged") or "").strip()
    neg = str(old_meta.get("negative") or st.get("negative") or "").strip()
    if not pos:
        raise ValueError("Ảnh không có prompt trong metadata nên không làm đẹp được.")
    seed = old_meta.get("seed")
    try:
        seed = int(seed)
    except (TypeError, ValueError):
        seed = random.randint(1, 2**31 - 1)
    if seed < 0:
        seed = random.randint(1, 2**31 - 1)

    # Dựng lại phần model/LoRA/CLIP/VAE đúng như lúc gen (build_workflow), rồi bỏ phần txt2img.
    base, _ = build_workflow(
        style_id=style_id, prompt=pos, negative=None, width=None, height=None, seed=seed, steps=None,
        upscale=False, instantid=False, disable_instantid=True,
        force_engine="sdxl" if engine == "sdxl_instantid" else None,
        disable_anima_2pass=True,
    )
    if engine == "anima":
        sampler_id, pos_id, neg_id, drop = "9", "5", "20", ("8", "9", "14", "16", "17", "99")
        vae_ref: list = ["7", 0]
    else:
        sampler_id, pos_id, neg_id, drop = "3", "6", "7", ("5", "3", "8", "99")
        vae_ref = ["1", 2]
    base[pos_id]["inputs"]["text"] = pos
    base[neg_id]["inputs"]["text"] = neg
    model_ref = base[sampler_id]["inputs"]["model"]
    clip_ref = base[pos_id]["inputs"]["clip"]
    sampler_name = base[sampler_id]["inputs"]["sampler_name"]
    scheduler = base[sampler_id]["inputs"]["scheduler"]
    for k in drop:
        base.pop(k, None)
    graph: dict = base
    pos_ref, neg_ref = [pos_id, 0], [neg_id, 0]

    if engine == "anima":
        g_steps = int(bcfg("beautify_anima_steps"))
        g_cfg = float(bcfg("beautify_anima_cfg"))
        g_den = float(bcfg("beautify_anima_denoise"))
        d_steps = int(bcfg("beautify_anima_detail_steps"))
        d_cfg = float(bcfg("beautify_anima_detail_cfg"))
    else:
        g_steps = d_steps = int(st.get("steps", 25))
        g_cfg = d_cfg = float(st.get("cfg", 6.0))
        g_den = float(bcfg("beautify_sdxl_denoise"))

    scale = float(bcfg("beautify_scale"))
    if src_size:
        tw = max(64, int(round(src_size[0] * scale / 8.0)) * 8)
        th = max(64, int(round(src_size[1] * scale / 8.0)) * 8)
    else:
        tw = th = 0
    tiled = bool(tw and th and (tw * th) / 1_000_000.0 > float(bcfg("beautify_tile_mp")))
    tile_size = int(bcfg("beautify_tile_size"))

    graph["200"] = {"class_type": "LoadImage", "inputs": {"image": image_name}}
    graph["201"] = {
        "class_type": "UpscaleModelLoader",
        "inputs": {"model_name": cfg().get("upscale_model", "4x-UltraSharp.pth")},
    }
    graph["202"] = {
        "class_type": "ImageUpscaleWithModel",
        "inputs": {"upscale_model": ["201", 0], "image": ["200", 0]},
    }
    if tw and th:
        graph["203"] = {
            "class_type": "ImageScale",
            "inputs": {"image": ["202", 0], "upscale_method": "lanczos", "width": tw, "height": th, "crop": "disabled"},
        }
    else:
        graph["203"] = {
            "class_type": "ImageScaleBy",
            "inputs": {"image": ["202", 0], "upscale_method": "lanczos", "scale_by": scale / 4.0},
        }
    if tiled:
        graph["204"] = {
            "class_type": "VAEEncodeTiled",
            "inputs": {"pixels": ["203", 0], "vae": vae_ref, "tile_size": tile_size, "overlap": 64,
                       "temporal_size": 64, "temporal_overlap": 8},
        }
    else:
        graph["204"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["203", 0], "vae": vae_ref}}
    graph["205"] = {
        "class_type": "KSampler",
        "inputs": {
            "seed": seed, "steps": g_steps, "cfg": g_cfg, "sampler_name": sampler_name, "scheduler": scheduler,
            "denoise": max(0.05, min(g_den, 0.6)),
            "model": model_ref, "positive": pos_ref, "negative": neg_ref, "latent_image": ["204", 0],
        },
    }
    if tiled:
        graph["206"] = {
            "class_type": "VAEDecodeTiled",
            "inputs": {"samples": ["205", 0], "vae": vae_ref, "tile_size": tile_size, "overlap": 64,
                       "temporal_size": 64, "temporal_overlap": 8},
        }
    else:
        graph["206"] = {"class_type": "VAEDecode", "inputs": {"samples": ["205", 0], "vae": vae_ref}}

    # Mặt: FaceDetailer, denoise có trần cứng.
    face_den = max(0.05, min(float(bcfg("beautify_face_denoise")), float(bcfg("beautify_face_denoise_max"))))
    graph["210"] = {"class_type": "UltralyticsDetectorProvider", "inputs": {"model_name": str(bcfg("beautify_face_model"))}}
    graph["211"] = {
        "class_type": "FaceDetailer",
        "inputs": {
            "image": ["206", 0], "model": model_ref, "clip": clip_ref, "vae": vae_ref,
            "guide_size": float(bcfg("beautify_face_guide")), "guide_size_for": True,
            "max_size": float(bcfg("beautify_face_max_size")),
            "seed": seed, "steps": d_steps, "cfg": d_cfg, "sampler_name": sampler_name, "scheduler": scheduler,
            "positive": pos_ref, "negative": neg_ref, "denoise": face_den,
            "feather": int(bcfg("beautify_face_feather")), "noise_mask": True, "force_inpaint": True,
            "bbox_threshold": float(bcfg("beautify_face_threshold")),
            "bbox_dilation": int(bcfg("beautify_face_dilation")),
            "bbox_crop_factor": float(bcfg("beautify_face_crop_factor")),
            "sam_detection_hint": "center-1", "sam_dilation": 0, "sam_threshold": 0.93, "sam_bbox_expansion": 0,
            "sam_mask_hint_threshold": 0.7, "sam_mask_hint_use_negative": "False",
            "drop_size": 10, "bbox_detector": ["210", 0], "wildcard": "",
            "cycle": max(1, int(bcfg("beautify_face_cycles"))),
            "inpaint_model": False, "noise_mask_feather": 20,
            "tiled_encode": bool(tiled), "tiled_decode": bool(tiled),
        },
    }
    last_image = ["211", 0]

    hand_den = None
    if with_hands and bool(bcfg("beautify_hand_enabled")):
        hand_den = max(0.05, min(float(bcfg("beautify_hand_denoise")), 0.6))
        graph["220"] = {"class_type": "UltralyticsDetectorProvider", "inputs": {"model_name": str(bcfg("beautify_hand_model"))}}
        graph["221"] = {
            "class_type": "BboxDetectorSEGS",
            "inputs": {
                "bbox_detector": ["220", 0], "image": last_image,
                "threshold": float(bcfg("beautify_hand_threshold")),
                "dilation": int(bcfg("beautify_hand_dilation")),
                "crop_factor": float(bcfg("beautify_hand_crop_factor")),
                "drop_size": 10, "labels": "all",
            },
        }
        graph["222"] = {
            "class_type": "ImpactSEGSOrderedFilter",
            "inputs": {
                "segs": ["221", 0], "target": "area(=w*h)", "order": True,
                "take_start": 0, "take_count": max(1, int(bcfg("beautify_hand_max_regions"))),
            },
        }
        graph["223"] = {
            "class_type": "DetailerForEach",
            "inputs": {
                "image": last_image, "segs": ["222", 0], "model": model_ref, "clip": clip_ref, "vae": vae_ref,
                "guide_size": float(bcfg("beautify_hand_guide")), "guide_size_for": True,
                "max_size": float(bcfg("beautify_hand_max_size")),
                "seed": seed, "steps": d_steps, "cfg": d_cfg, "sampler_name": sampler_name, "scheduler": scheduler,
                "positive": pos_ref, "negative": neg_ref, "denoise": hand_den,
                "feather": int(bcfg("beautify_hand_feather")), "noise_mask": True, "force_inpaint": True,
                "wildcard": "", "cycle": 1,
                "inpaint_model": False, "noise_mask_feather": 20,
                "tiled_encode": bool(tiled), "tiled_decode": bool(tiled),
            },
        }
        last_image = ["223", 0]

    prefix = cfg().get("output_prefix", "prompt_studio")
    graph["99"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": f"{prefix}/lamdep", "images": last_image}}

    params = {
        "style_id": style_id, "engine": engine, "scale": scale, "target_size": [tw, th] if tw else None,
        "global_steps": g_steps, "global_cfg": g_cfg, "global_denoise": graph["205"]["inputs"]["denoise"],
        "sampler": sampler_name, "scheduler": scheduler, "tiled_vae": tiled,
        "face_denoise": face_den, "face_guide": float(bcfg("beautify_face_guide")),
        "hand_denoise": hand_den, "hand_regions_max": int(bcfg("beautify_hand_max_regions")) if hand_den else 0,
        "detail_steps": d_steps, "detail_cfg": d_cfg,
    }
    return graph, params


def beautify_existing_file(filename: str, style_override: str | None = None) -> dict:
    """Làm đẹp một ảnh đã có trong output studio → ảnh mới `<tên>_lamdep.png`. Trả {meta, images}."""
    name = Path(filename).name
    src = (OUT_DIR / name).resolve()
    if not str(src).startswith(str(OUT_DIR.resolve())) or not src.is_file():
        raise FileNotFoundError(f"Không tìm thấy ảnh: {name}")
    old_meta: dict = {}
    mp = Path(str(src) + ".json")
    if mp.exists():
        try:
            old_meta = load_json(mp)
        except Exception:
            old_meta = {}
    if not old_meta:
        raise ValueError("Ảnh không có file metadata (.json) nên không biết style/prompt gốc để làm đẹp.")

    src_size = image_dimensions(src)
    staged = stage_image_for_comfy(src)
    graph, params = build_beautify_workflow(staged, old_meta, src_size, style_override=style_override)
    t0 = time.time()
    try:
        job = queue_and_wait(graph)
    except RuntimeError as e:
        # Lỗi ở khâu tay (không phải mặt/sampler) → thử lại không có tay, ảnh vẫn được làm đẹp.
        if "223" in str(e) or "221" in str(e) or "222" in str(e) or "220" in str(e):
            print(f"[beautify] khâu tay lỗi, thử lại không tay: {e}", flush=True)
            graph, params = build_beautify_workflow(staged, old_meta, src_size, style_override=style_override, with_hands=False)
            params["hands_skipped_error"] = str(e)[:200]
            job = queue_and_wait(graph)
        else:
            raise
    elapsed = round(time.time() - t0, 1)

    stem = Path(name).stem
    if not stem.endswith("_lamdep"):
        stem = stem + "_lamdep"
    tw_th = params.get("target_size") or [None, None]
    style_id = str(params["style_id"])
    meta = {
        **{k: v for k, v in old_meta.items() if k not in ("filename", "comfy_file", "favorite")},
        "style_id": style_id,
        "style_label": (styles().get(style_id) or {}).get("label") or old_meta.get("style_label") or style_id,
        "seed": old_meta.get("seed", 0) if old_meta.get("seed") is not None else 0,
        "positive": old_meta.get("positive") or old_meta.get("prompt_merged") or "",
        "width": tw_th[0] or old_meta.get("width"),
        "height": tw_th[1] or old_meta.get("height"),
        "beautify": True,
        "beautify_source": name,
        "beautify_params": params,
        "beautify_seconds": elapsed,
    }
    images = save_job_images(job, meta, final_name=stem)
    if not images:
        raise RuntimeError("Làm đẹp xong nhưng không có ảnh output")
    for im in images:
        im["width"] = meta.get("width")
        im["height"] = meta.get("height")
        im["beautify_source"] = name
    return {"meta": meta, "images": images, "seconds": elapsed}


# Wan I2V: giây → (frames step-4, steps). 16fps → duration≈(length-1)/16
I2V_DURATION_PRESETS: dict[int, tuple[int, int]] = {
    2: (33, 12),   # ~2s · nhanh hơn
    3: (49, 14),   # ~3s
    4: (65, 16),   # ~4s
    5: (81, 18),   # ~5s · lâu hơn trên 12GB
}

DEFAULT_I2V_MOTION = (
    "natural subtle motion, gentle breathing, slight camera drift, "
    "keep the same subject, continuous motion"
)
DEFAULT_I2V_NEGATIVE = (
    "static, still frame, freeze, blurry, low quality, morphing face, "
    "different person, extra limbs, text, watermark, jitter, camera cut, morph"
)


def i2v_size_from_meta(old_meta: dict) -> tuple[int, int]:
    """Portrait mặc định 480x832; landscape 832x480. Giữ tỉ lệ gần meta nếu có."""
    w = int(old_meta.get("width") or 720)
    h = int(old_meta.get("height") or 1280)
    if h >= w:
        return 480, 832
    return 832, 480


def build_i2v_workflow(
    *,
    image_name: str,
    motion_prompt: str,
    negative: str,
    width: int,
    height: int,
    length: int,
    seed: int,
    steps: int,
    fast_mode: bool = True,
) -> dict:
    conf = cfg()
    unet = conf.get("i2v_unet", "wan2.1_i2v_480p_14B_fp8_scaled.safetensors")
    clip = conf.get("i2v_text_encoder", "umt5_xxl_fp8_e4m3fn_scaled.safetensors")
    vae = conf.get("i2v_vae", "wan_2.1_vae.safetensors")
    clip_vision = conf.get("i2v_clip_vision", "clip_vision_h.safetensors")
    fps = float(conf.get("i2v_fps", 16))

    lora_4step = "wan2.1_i2v_lora_rank64_lightx2v_4step.safetensors"
    has_lora = ((COMFY_DIR / "models" / "loras") / lora_4step).exists()
    use_fast = bool(fast_mode and has_lora)

    graph = {
        "37": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": unet, "weight_dtype": "default"},
        },
        "38": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": clip, "type": "wan", "device": "default"},
        },
        "39": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": vae},
        },
        "49": {
            "class_type": "CLIPVisionLoader",
            "inputs": {"clip_name": clip_vision},
        },
        "52": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": motion_prompt, "clip": ["38", 0]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative, "clip": ["38", 0]},
        },
        "51": {
            "class_type": "CLIPVisionEncode",
            "inputs": {
                "clip_vision": ["49", 0],
                "image": ["52", 0],
                "crop": "center",
            },
        },
        "50": {
            "class_type": "WanImageToVideo",
            "inputs": {
                "positive": ["6", 0],
                "negative": ["7", 0],
                "vae": ["39", 0],
                "clip_vision_output": ["51", 0],
                "start_image": ["52", 0],
                "width": int(width),
                "height": int(height),
                "length": int(length),
                "batch_size": 1,
            },
        },
    }

    if use_fast:
        graph["36"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": ["37", 0],
                "lora_name": lora_4step,
                "strength_model": 1.0,
            },
        }
        model_sampling_ref = ["36", 0]
        shift_val = 5.0
        k_steps = 4
        k_cfg = 1.0
        k_sampler = "euler"
        k_scheduler = "simple"
    else:
        model_sampling_ref = ["37", 0]
        shift_val = 8.0
        k_steps = int(steps)
        k_cfg = 5.0
        k_sampler = "uni_pc"
        k_scheduler = "simple"

    graph["54"] = {
        "class_type": "ModelSamplingSD3",
        "inputs": {"model": model_sampling_ref, "shift": shift_val},
    }
    graph["3"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": ["54", 0],
            "positive": ["50", 0],
            "negative": ["50", 1],
            "latent_image": ["50", 2],
            "seed": int(seed),
            "steps": k_steps,
            "cfg": k_cfg,
            "sampler_name": k_sampler,
            "scheduler": k_scheduler,
            "denoise": 1.0,
        },
    }
    graph["8"] = {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["3", 0], "vae": ["39", 0]},
    }
    graph["55"] = {
        "class_type": "CreateVideo",
        "inputs": {"images": ["8", 0], "fps": fps},
    }
    graph["56"] = {
        "class_type": "SaveVideo",
        "inputs": {
            "video": ["55", 0],
            "filename_prefix": "video/cps_i2v",
            "format": "auto",
            "codec": "auto",
        },
    }
    return graph


def save_job_videos(job: dict, meta: dict) -> list[dict]:
    """Lấy mp4 từ output Comfy → studio/output/clips/."""
    CLIPS_DIR.mkdir(exist_ok=True)
    saved: list[dict] = []
    outputs = job.get("outputs") or {}
    for node_out in outputs.values():
        for img in node_out.get("images") or []:
            fname = img.get("filename") or ""
            if not fname.lower().endswith((".mp4", ".webm", ".mkv")):
                continue
            q = urllib.parse.urlencode(
                {
                    "filename": fname,
                    "subfolder": img.get("subfolder", ""),
                    "type": img.get("type", "output"),
                }
            )
            raw = None
            for _attempt in range(4):
                try:
                    raw = comfy(f"/view?{q}", timeout=180)
                    if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
                        break
                except Exception:
                    pass
                time.sleep(0.5)

            if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
                for cand in (
                    (COMFY_DIR / "output") / img.get("subfolder", "") / fname,
                    ROOT.parent / "ComfyUI" / "output" / img.get("subfolder", "") / fname,
                ):
                    if cand.is_file():
                        try:
                            raw = cand.read_bytes()
                            break
                        except Exception:
                            pass

            if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
                continue
            stamp = time.strftime("%Y%m%d_%H%M%S")
            seed = meta.get("seed", 0)
            dur = meta.get("duration_sec", "")
            name = f"{stamp}_i2v_{dur}s_{seed}_{Path(fname).name}"
            dest = CLIPS_DIR / name
            dest.write_bytes(raw)
            meta_path = Path(str(dest) + ".json")
            save_json(meta_path, {**meta, "filename": name, "comfy_file": img})
            rel = f"clips/{name}"
            saved.append(
                {
                    "filename": name,
                    "url": f"/output/{urllib.parse.quote(rel)}",
                    "seed": seed,
                    "duration_sec": meta.get("duration_sec"),
                    "length": meta.get("length"),
                    "i2v_source": meta.get("i2v_source", ""),
                    "kind": "video",
                    "mtime": int(time.time()),
                }
            )
    return saved


def i2v_existing_file(
    filename: str,
    *,
    duration_sec: int = 3,
    motion_prompt: str | None = None,
    seed: int | None = None,
    fast_mode: bool = True,
) -> dict:
    """Ảnh studio → clip Wan I2V. duration_sec ∈ {2,3,4,5}."""
    try:
        duration_sec = int(duration_sec)
    except (TypeError, ValueError) as e:
        raise ValueError("duration_sec phải là số") from e
    if duration_sec not in I2V_DURATION_PRESETS:
        raise ValueError(
            f"duration_sec chỉ nhận {sorted(I2V_DURATION_PRESETS)} (từ 2s trở lên)"
        )
    length, steps = I2V_DURATION_PRESETS[duration_sec]

    lora_4step = "wan2.1_i2v_lora_rank64_lightx2v_4step.safetensors"
    has_lora = ((COMFY_DIR / "models" / "loras") / lora_4step).exists()
    use_fast = bool(fast_mode and has_lora)
    if use_fast:
        steps = 4

    name = Path(filename).name
    src = (OUT_DIR / name).resolve()
    if not str(src).startswith(str(OUT_DIR.resolve())) or not src.is_file():
        raise FileNotFoundError(f"Không tìm thấy ảnh: {name}")

    old_meta: dict = {}
    mp = Path(str(src) + ".json")
    if mp.exists():
        try:
            old_meta = load_json(mp)
        except Exception:
            old_meta = {}

    motion = (motion_prompt or "").strip() or DEFAULT_I2V_MOTION
    neg = DEFAULT_I2V_NEGATIVE
    width, height = i2v_size_from_meta(old_meta)
    if seed is None or int(seed) < 0:
        seed_i = random.randint(1, 2**31 - 1)
    else:
        seed_i = int(seed)

    staged = stage_image_for_comfy(src)
    # stage_image uses cps_up_ prefix; fine for LoadImage
    graph = build_i2v_workflow(
        image_name=staged,
        motion_prompt=motion,
        negative=neg,
        width=width,
        height=height,
        length=length,
        seed=seed_i,
        steps=steps,
        fast_mode=use_fast,
    )
    meta = {
        "style_id": old_meta.get("style_id") or "i2v",
        "style_label": old_meta.get("style_label") or "Wan I2V",
        "seed": seed_i,
        "width": width,
        "height": height,
        "steps": steps,
        "fast_mode": use_fast,
        "positive": motion,
        "negative": neg,
        "engine": "wan_i2v",
        "i2v": True,
        "i2v_source": name,
        "duration_sec": duration_sec,
        "length": length,
        "fps": float(cfg().get("i2v_fps", 16)),
    }
    # 5s trên 12GB có thể ~15–20 phút
    job = queue_and_wait(graph, timeout_s=2400)
    clips = save_job_videos(job, meta)
    if not clips:
        raise RuntimeError("I2V xong nhưng không có file video output")
    return {"meta": meta, "clips": clips}


# MiniMax H3: thời lượng giây → số frame (snapped 17k+5, 24fps)
# 2s: 56 frame (~2.3s · siêu tốc ~45s)
# 3s: 73 frame (~3.0s · nhanh ~60s)
# 5s: 124 frame (~5.1s · chuẩn đẹp có tiếng ~85s)
# 10s: 243 frame (~10.1s · cinematic ~2.5p)
H3_DURATION_PRESETS: dict[int, int] = {
    2: 56,
    3: 73,
    5: 124,
    10: 243,
}

DEFAULT_H3_PROMPT = (
    "The woman turns to camera, smiling warmly, holding a warm cup of coffee, "
    "soft gentle breathing, sweet smile, ambient cozy coffee shop sound, gentle rain outside, 24fps"
)


def h3_size_from_meta(old_meta: dict) -> tuple[int, int]:
    """H3 canvas: 768 on short edge, max 768*1344. Portrait 768x1344, Landscape 1344x768."""
    w = int(old_meta.get("width") or 768)
    h = int(old_meta.get("height") or 1344)
    if h > w:
        return 768, 1344
    elif w > h:
        return 1344, 768
    return 768, 768


def build_h3_workflow(
    *,
    image_name: str,
    prompt: str,
    width: int,
    height: int,
    length: int,
    seed: int,
    steps: int = 4,
) -> dict:
    conf = cfg()
    unet = conf.get("h3_unet", "minimax_h3_fl2va_pruned_int8_convrot.safetensors")
    clip = conf.get("h3_text_encoder", "qwen3vl_32b_minimax_h3_int8_convrot.safetensors")
    video_vae = conf.get("h3_video_vae", "minimax_h3_video_vae_int8_convrot.safetensors")
    audio_vae = conf.get("h3_audio_vae", "minimax_h3_audio_vae_fp32.safetensors")
    lora_turbo = conf.get(
        "h3_lora_turbo",
        "minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors",
    )

    return {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": unet, "weight_dtype": "default"},
        },
        "2": {
            "class_type": "MiniMaxH3SigmaShift",
            "inputs": {"model": ["1", 0], "shift_video": 12.0, "shift_audio": 3.0},
        },
        "3": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": ["2", 0], "lora_name": lora_turbo, "strength_model": 1.0},
        },
        "4": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": clip, "type": "minimax", "device": "default"},
        },
        "5": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": video_vae},
        },
        "6": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": audio_vae},
        },
        "7": {
            "class_type": "LoadImage",
            "inputs": {"image": image_name},
        },
        "8": {
            "class_type": "MiniMaxH3ImageToVideo",
            "inputs": {
                "clip": ["4", 0],
                "vae": ["5", 0],
                "first_frame": ["7", 0],
                "prompt": prompt,
                "width": int(width),
                "height": int(height),
                "length": int(length),
            },
        },
        "9": {
            "class_type": "ConditioningZeroOut",
            "inputs": {"conditioning": ["8", 0]},
        },
        "10": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["3", 0],
                "positive": ["8", 0],
                "negative": ["9", 0],
                "latent_image": ["8", 1],
                "seed": int(seed),
                "steps": int(steps),
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
        "11": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["10", 0], "vae": ["5", 0]},
        },
        "12": {
            "class_type": "VAEDecodeAudio",
            "inputs": {"samples": ["10", 0], "vae": ["6", 0]},
        },
        "13": {
            "class_type": "CreateVideo",
            "inputs": {"images": ["11", 0], "audio": ["12", 0], "fps": 24.0},
        },
        "14": {
            "class_type": "SaveVideo",
            "inputs": {"video": ["13", 0], "filename_prefix": "video/cps_h3", "format": "mp4"},
        },
    }


def h3_existing_file(
    filename: str,
    *,
    duration_sec: int = 5,
    motion_prompt: str | None = None,
    seed: int | None = None,
) -> dict:
    try:
        duration_sec = int(duration_sec)
    except (TypeError, ValueError):
        duration_sec = 5
    if duration_sec not in H3_DURATION_PRESETS:
        closest = min(H3_DURATION_PRESETS.keys(), key=lambda x: abs(x - duration_sec))
        duration_sec = closest
    length = H3_DURATION_PRESETS[duration_sec]

    name = Path(filename).name
    src = (OUT_DIR / name).resolve()
    if not str(src).startswith(str(OUT_DIR.resolve())) or not src.is_file():
        raise FileNotFoundError(f"Không tìm thấy ảnh: {name}")

    old_meta: dict = {}
    mp = Path(str(src) + ".json")
    if mp.exists():
        try:
            old_meta = load_json(mp)
        except Exception:
            old_meta = {}

    prompt = (motion_prompt or "").strip() or DEFAULT_H3_PROMPT
    width, height = h3_size_from_meta(old_meta)
    if seed is None or int(seed) < 0:
        seed_i = random.randint(1, 2**31 - 1)
    else:
        seed_i = int(seed)

    staged = stage_image_for_comfy(src)
    graph = build_h3_workflow(
        image_name=staged,
        prompt=prompt,
        width=width,
        height=height,
        length=length,
        seed=seed_i,
        steps=4,
    )
    meta = {
        "style_id": old_meta.get("style_id") or "h3_i2v",
        "style_label": "MiniMax H3 (Audio + Video)",
        "seed": seed_i,
        "width": width,
        "height": height,
        "steps": 4,
        "fast_mode": True,
        "positive": prompt,
        "engine": "minimax_h3",
        "i2v": True,
        "i2v_source": name,
        "duration_sec": duration_sec,
        "length": length,
        "fps": 24.0,
    }
    job = queue_and_wait(graph, timeout_s=1800)
    clips = save_job_videos(job, meta)
    if not clips:
        raise RuntimeError("MiniMax H3 xong nhưng không tìm thấy file video output")
    return {"meta": meta, "clips": clips}



class Handler(BaseHTTPRequestHandler):
    server_version = "ComfyPromptStudio/1.0"

    def address_string(self) -> str:
        # Tra ve IP truc tiep, tranh reverse DNS lookup gay treo 10-30s khi client LAN ket noi
        return self.client_address[0] if self.client_address else "unknown"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[studio] {self.address_string()} {fmt % args}", flush=True)

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, code: int, obj: dict | list) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self._cors()
        self.end_headers()
        self.wfile.write(raw)

    def _bytes(self, code: int, data: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            data = (STATIC / "index.html").read_bytes()
            return self._bytes(200, data, "text/html; charset=utf-8")
        if path.startswith("/output/"):
            name = urllib.parse.unquote(path[len("/output/") :])
            rel = Path(name)
            if rel.is_absolute() or ".." in rel.parts:
                return self._json(404, {"error": "Không tìm thấy ảnh"})
            fp = (OUT_DIR / rel).resolve()
            out_root = OUT_DIR.resolve()
            if not str(fp).startswith(str(out_root)) or not fp.is_file():
                return self._json(404, {"error": "Không tìm thấy ảnh"})
            ctype = mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
            return self._bytes(200, fp.read_bytes(), ctype)
        if path == "/api/status":
            ok = comfy_ok()
            ai_queue = AI_QUEUE.snapshot()
            queue_running = 0
            queue_pending = 0
            if ok:
                try:
                    q = comfy("/queue", timeout=3) or {}
                    queue_running = len(q.get("queue_running") or [])
                    queue_pending = len(q.get("queue_pending") or [])
                except Exception:
                    pass
            return self._json(
                200,
                {
                    "comfy_ok": ok,
                    "comfy_url": cfg()["comfy_url"],
                    "ollama_ok": ollama_ok(),
                    "vision_ready": ollama_ok(),
                    "vision_provider": (cfg().get("vision_provider") or "ollama"),
                    "vision_model": cfg().get("ollama_vision_model", "qwen3.5:4b"),
                    "queue_running": queue_running,
                    "queue_pending": queue_pending,
                    "studio_running": ai_queue["running"],
                    "studio_waiting": ai_queue["waiting"],
                },
            )
        if path.startswith("/refs/"):
            name = urllib.parse.unquote(path[len("/refs/") :])
            rel = Path(name)
            if rel.is_absolute() or ".." in rel.parts:
                return self._json(404, {"error": "Không tìm thấy ref"})
            fp = (ROOT / "refs" / rel).resolve()
            refs_root = (ROOT / "refs").resolve()
            if not str(fp).startswith(str(refs_root)) or not fp.is_file():
                return self._json(404, {"error": "Không tìm thấy ref"})
            ctype = mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
            return self._bytes(200, fp.read_bytes(), ctype)
        if path == "/api/qwen-refs":
            return self._json(200, {"refs": list_qwen_default_refs(), "max": QWEN_REF_MAX})
        if path == "/api/styles":
            data = []
            for sid, st in styles().items():
                data.append(
                    {
                        "id": sid,
                        "label": st.get("label", sid),
                        "desc": st.get("desc", ""),
                        "width": st.get("width"),
                        "height": st.get("height"),
                        "engine": st.get("engine"),
                        "qwen_disable_default_refs": bool(st.get("qwen_disable_default_refs")),
                        "qwen_disable_identity_lock": bool(st.get("qwen_disable_identity_lock")),
                    }
                )
            return self._json(200, {"styles": data, "default": cfg().get("default_style")})
        if path == "/api/characters":
            data = []
            for cid, ch in characters().items():
                data.append(
                    {
                        "id": cid,
                        "label": ch.get("label", cid),
                        "prompt": ch.get("prompt", ""),
                    }
                )
            return self._json(200, {"characters": data})
        if path == "/api/history":
            return self._json(200, {"items": list_recent()})
        if path == "/api/projects":
            return self._json(200, {"projects": project_items()})
        if path == "/api/recipes":
            return self._json(200, {"recipes": load_list(RECIPES_PATH)})
        if path == "/api/gpt/status":
            try:
                result = subprocess.run(
                    codex_command("login", "status"), cwd=str(ROOT), stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
                )
                logged_in = result.returncode == 0 and "logged" in (result.stdout + result.stderr).lower()
                return self._json(200, {"ok": True, "logged_in": logged_in, "message": (result.stdout or result.stderr).strip()})
            except Exception as e:
                return self._json(200, {"ok": False, "logged_in": False, "message": str(e)})
        if path == "/api/i2v-presets":
            fps = float(cfg().get("i2v_fps", 16))
            items = []
            for sec in sorted(I2V_DURATION_PRESETS):
                length, steps = I2V_DURATION_PRESETS[sec]
                items.append(
                    {
                        "duration_sec": sec,
                        "length": length,
                        "steps": steps,
                        "fps": fps,
                        "label": f"{sec}s",
                        "hint": {
                            2: "nhanh · ~5–8 phút (12GB)",
                            3: "cân bằng · ~8–12 phút",
                            4: "dài hơn · ~12–16 phút",
                            5: "xem đã · ~15–20 phút",
                        }.get(sec, ""),
                    }
                )
            return self._json(200, {"presets": items, "default": 3})
        if path == "/api/scenes":
            data = []
            for sid, sc in scenes().items():
                data.append(
                    {
                        "id": sid,
                        "label": sc.get("label", sid),
                        "category": sc.get("category", "Khác"),
                        "desc": sc.get("desc", ""),
                        "prompt": sc.get("prompt", ""),
                        "prompt_vi": sc.get("prompt_vi", ""),
                    }
                )
            return self._json(200, {"scenes": data})
        return self._json(404, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/generate":
                return self._generate()
            if path == "/api/img2img":
                return self._img2img()
            if path == "/api/upscale":
                return self._upscale()
            if path == "/api/beautify":
                return self._beautify()
            if path == "/api/i2v":
                return self._i2v()
            if path == "/api/translate":
                return self._translate()
            if path == "/api/enhance-prompt":
                return self._enhance_prompt()
            if path == "/api/develop-variants":
                return self._develop_variants()
            if path == "/api/develop-grok":
                return self._develop_grok()
            if path == "/api/favorite":
                return self._favorite()
            if path == "/api/delete":
                return self._delete()
            if path == "/api/image-to-prompt":
                return self._image_to_prompt()
            if path == "/api/read-link":
                return self._read_link()
            if path == "/api/fetch-image":
                return self._fetch_image()
            if path == "/api/open-output":
                return self._open_output()
            if path == "/api/clear-queue":
                return self._clear_queue()
            if path == "/api/free-ram":
                return self._free_ram()
            if path == "/api/start-comfy":
                return self._start_comfy()
            if path == "/api/projects/save":
                return self._save_project()
            if path == "/api/projects/delete":
                return self._delete_project()
            if path == "/api/recipes/save":
                return self._save_recipe()
            if path == "/api/recipes/delete":
                return self._delete_recipe()
            if path == "/api/gpt/prompt":
                return self._gpt_prompt()
            return self._json(404, {"error": "Not found"})
        except ComfyRejectedError as e:
            return self._json(e.status, {"error": str(e), "comfy_status": e.http_code, "warnings": []})
        except urllib.error.HTTPError as e:
            # Phải bắt TRƯỚC URLError (HTTPError là lớp con của URLError).
            return self._json(502, {"error": f"Dịch vụ phía sau trả lỗi HTTP {e.code}: {e.reason}"})
        except urllib.error.URLError as e:
            return self._json(502, {"error": f"Không nối được ComfyUI: {e}"})
        except Exception as e:
            return self._json(500, {"error": str(e)})

    @queued_ai_job
    def _generate(self) -> None:
        body = self._read_json()
        warnings: list[str] = []
        prompt_en = (body.get("prompt") or "").strip()
        prompt_vi = (body.get("prompt_vi") or "").strip()
        lock_la = False  # khoá nhân vật đã bỏ 06/12/2026
        if not prompt_en and not prompt_vi and not lock_la and not body.get("character_id"):
            return self._json(400, {"error": "Chưa có prompt (Anh/Việt) và chưa lock nhân vật"})
        if not comfy_ok():
            return self._json(
                503,
                {
                    "error": "ComfyUI chưa chạy. Mở ComfyUI trước (thường http://127.0.0.1:8188)."
                },
            )
        style_id = body.get("style_id") or cfg().get("default_style")
        character_id = None
        if body.get("character_id") and body.get("character_id") != "main_character":
            character_id = str(body.get("character_id")).strip()
        selected_style = styles().get(style_id) or {}
        if selected_style.get("qwen_disable_identity_lock") and not lock_la:
            character_id = None
        is_qwen_style = selected_style.get("engine") == "qwen_image21"
        use_instantid = bool(body.get("instantid") or body.get("instant_id"))
        lock_nam = bool(body.get("lock_nam") or body.get("lock_male")) and style_id != "__none__"
        prompt_provenance = validate_prompt_provenance(
            body.get("prompt_provenance"),
            prompt_en,
            str(style_id),
            lock_la,
            bool(body.get("lock_nam") or body.get("lock_male")),
        )
        is_qwen_char_lock = bool(character_id == "main_character") and is_qwen_style
        face_swap_on = parse_face_swap_flag(body)

        # Ref danh tính (Qwen): client gửi ref_images → dùng đúng danh sách đó; không gửi → mặc định cũ.
        try:
            requested_refs = requested_qwen_refs(body)
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        ref_list: list[str] | None = None
        if is_qwen_style:
            ref_list = resolve_qwen_ref_names(
                requested_refs, style=selected_style, lock_character=is_qwen_char_lock,
            )
        staged_inputs: list[str] = []  # file tạm trong ComfyUI/input, xoá khi xong
        def cleanup_anchor() -> None:
            for name in staged_inputs:
                try:
                    (resolve_comfy_input_dir() / name).unlink(missing_ok=True)
                except Exception:
                    pass
        face_ref_file: str | None = None
        if body.get("face_ref_base64"):
            if not is_qwen_style:
                warnings.append("Ảnh khuôn mặt chỉ dùng được với style Qwen 2.1 — style này bỏ qua ảnh mặt.")
            else:
                try:
                    face_ref_file = stage_face_ref(body)
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                if face_ref_file:
                    staged_inputs.append(face_ref_file)
                    if requested_refs is None:
                        # Ảnh mặt tự tải + không chọn ref → chỉ dùng ảnh mặt, không trộn ref mặc định
                        # (trộn 2 khuôn mặt khác nhau làm Qwen lai mặt).
                        ref_list = []
        # Câu danh tính ngắn (bỏ prompt_photoreal / Ollama face authority) chỉ khi có ảnh mặt tải lên
        # hoặc có ref mà không khoá nhân vật. Khoá nhân vật → hành vi cũ.
        identity_locked = bool(character_id)
        qwen_has_face_refs = is_qwen_style and qwen_short_identity_mode(face_ref_file, ref_list or [], identity_locked)

        lock_profile = "" if qwen_has_face_refs else character_lock_profile(character_id, style_id)
        prompt, translated = prompt_en, ""
        if prompt_vi:
            if not ollama_ok():
                warnings.append(
                    "Ollama chưa chạy nên chưa dịch được phần tiếng Việt — "
                    + ("đã gửi nguyên văn cho Qwen." if is_qwen_style else "chỉ dùng prompt tiếng Anh.")
                )
                prompt = prompt_en
                if is_qwen_style or not prompt_en:
                    prompt = ", ".join(p for p in (prompt_en, prompt_vi) if p)
            else:
                try:
                    prompt, translated = merge_prompt(prompt_en, prompt_vi, locked_character_profile=lock_profile)
                except Exception as e:
                    warnings.append(f"Không gộp/dịch được bằng Ollama ({_short(e, 120)}) — dùng prompt gốc.")
                    prompt = ", ".join(p for p in (prompt_en, prompt_vi) if p) if (is_qwen_style or not prompt_en) else prompt_en
        if (
            character_id == "main_character"
            and not body.get("prompt_lock_reconciled")
            and not qwen_has_face_refs
        ):
            try:
                prompt, _ = rewrite_prompt_with_context(prompt, locked_character_profile=lock_profile)
            except Exception as e:
                warnings.append(f"Ollama không chỉnh được prompt khoá nhân vật ({_short(e, 120)}) — dùng prompt gốc.")
        qwen_identity_text = ""
        try:
            if is_qwen_char_lock:
                qwen_identity_text = qwen_character_profile()["minimal_text"]
                char_prompt = "" if qwen_has_face_refs else qwen_identity_text
                stripped_tags, cast_neg = [], ""
            else:
                prompt, char_prompt, stripped_tags, cast_neg = apply_character_lock(
                    prompt,
                    character_id,
                    style_id=style_id,
                    instantid=use_instantid,
                    lock_nam=lock_nam,
                )
        except Exception as e:
            cleanup_anchor()
            return self._json(400, {"error": str(e)})
        if lock_nam:
            male = ((characters().get("nam") or {}).get("prompt") or "").strip()
            if male:
                prompt = deduplicate_prompt_tags(f"{prompt}, {male}")
            prompt, more_neg = apply_cast_guard(prompt, lock_nam=True)
            if more_neg:
                cast_neg = deduplicate_prompt_tags(", ".join(x for x in (cast_neg, more_neg) if x))
        # negative thêm của nhân vật (nếu có) — style negative merge trong build_workflow
        neg_user = body.get("negative")
        extra_neg = ""
        if character_id and character_id in characters() and not is_qwen_char_lock:
            extra_neg = (characters()[character_id].get("negative_extra") or "").strip()
        if extra_neg:
            if cast_neg or lock_nam:
                extra_neg = filter_couple_safe_neg(extra_neg)
            base_neg = (neg_user or "").strip()
            neg_user = f"{base_neg}, {extra_neg}" if base_neg else extra_neg
        if cast_neg:
            base_neg = (neg_user or "").strip()
            neg_user = f"{base_neg}, {cast_neg}" if base_neg else cast_neg
        upscale = bool(body.get("upscale", False))
        try:
            batch = int(body.get("batch_count") or body.get("count") or 1)
        except (TypeError, ValueError):
            batch = 1
        batch = max(1, min(batch, 8))

        # Khung ảnh (tuỳ chọn): portrait | square | landscape. Không gửi → hành vi cũ.
        req_width, req_height = body.get("width"), body.get("height")
        qwen_latent_size: tuple[int, int] | None = None
        aspect_raw = body.get("aspect")
        aspect = parse_aspect(aspect_raw)
        if aspect_raw not in (None, "") and aspect is None:
            warnings.append(f"aspect '{_short(aspect_raw, 30)}' không hợp lệ (portrait/square/landscape) — dùng khung mặc định.")
        if aspect:
            aw, ah = aspect_dimensions(selected_style, aspect)
            if is_qwen_style:
                qwen_latent_size = (aw, ah)
            else:
                req_width, req_height = aw, ah
        if is_qwen_style and selected_style.get("qwen_fixed_latent") and aspect in (None, "portrait"):
            # Style có khung riêng (vd 4:5 = 896×1120): dùng đúng cỡ style, không làm tròn theo diện tích.
            qwen_latent_size = (int(selected_style["width"]), int(selected_style["height"]))

        seed_raw = body.get("seed")
        try:
            seed0 = int(seed_raw) if seed_raw is not None else -1
        except (TypeError, ValueError):
            seed0 = -1
        # Seed đa dạng: −1 = mỗi ảnh random độc lập (tránh seed+1 gần giống nhau).
        # Seed cố định + batch = nhảy stride lớn để vẫn khác rõ.
        if seed0 < 0:
            batch_seeds = [random.randint(1, 2**31 - 1) for _ in range(batch)]
        elif batch == 1:
            batch_seeds = [seed0]
        else:
            batch_seeds = [seed0 + i * 10007 for i in range(batch)]

        creative_mode = str(body.get("creative_mode") or "").strip().lower()
        creative_angles = CREATIVE_CAMERA_VARIATIONS if creative_mode == "camera_set" else []
        source_prompts = body.get("source_prompts") or []
        if not isinstance(source_prompts, list):
            source_prompts = []
        source_prompts = [str(x).strip() for x in source_prompts if str(x).strip()]

        anchor_ref: list[str] = []
        if is_qwen_style and body.get("anchor_image"):
            try:
                anchor_ref = [stage_base64_image(str(body.get("anchor_image")))]
                staged_inputs.extend(anchor_ref)
            except Exception as e:
                cleanup_anchor()
                return self._json(400, {"error": f"Ảnh neo không hợp lệ: {e}"})

        all_images: list[dict] = []
        last_meta: dict = {}
        for i, seed_i in enumerate(batch_seeds):
            creative_angle = creative_angles[i % len(creative_angles)] if creative_angles else ""
            prompt_for_image = f"{prompt}, {creative_angle}" if creative_angle else prompt
            build_warnings: list[str] = []
            try:
                graph, meta = build_workflow(
                    style_id=style_id,
                    prompt=prompt_for_image,
                    negative=neg_user,
                    width=req_width,
                    height=req_height,
                    seed=seed_i,
                    steps=body.get("steps"),
                    upscale=upscale,
                    instantid=use_instantid,
                    ref_images=ref_list if is_qwen_style else None,
                    qwen_identity_text=qwen_identity_text,
                    qwen_anchor_file=anchor_ref[0] if anchor_ref else None,
                    face_ref_file=face_ref_file,
                    qwen_latent_size=qwen_latent_size,
                    warnings=build_warnings,
                    qwen_identity_locked=identity_locked,
                    face_swap=face_swap_on,
                )
            except Exception as e:
                cleanup_anchor()
                return self._json(400, {"error": str(e)})
            for w in build_warnings:
                if w not in warnings:
                    warnings.append(w)
            meta["prompt_en"] = prompt_en
            meta["prompt_vi"] = prompt_vi
            meta["prompt_vi_translated"] = translated
            meta["prompt_merged"] = prompt
            meta["prompt_encoder_inputs"] = extract_prompt_encoder_inputs(graph)
            if prompt_provenance is not None:
                meta["prompt_provenance"] = prompt_provenance
            meta["creative_mode"] = creative_mode
            meta["creative_angle"] = creative_angle
            meta["creative_sources"] = source_prompts
            meta["character_id"] = character_id or ""
            meta["character_prompt"] = char_prompt
            meta["identity_stripped"] = stripped_tags
            meta["batch_index"] = i + 1
            meta["batch_count"] = batch
            meta["batch_seeds"] = batch_seeds
            meta["aspect"] = aspect or ""
            meta["face_ref"] = bool(face_ref_file)
            meta.setdefault("used_refs", [])
            meta.setdefault("face_swap", None)
            try:
                job = queue_and_wait(graph)
            except Exception:
                cleanup_anchor()
                raise
            if i == len(batch_seeds) - 1:
                cleanup_anchor()
            imgs = save_job_images(job, meta)
            all_images.extend(imgs)
            last_meta = meta

        cleanup_anchor()
        if not all_images:
            return self._json(500, {"error": "ComfyUI chạy xong nhưng không có ảnh output", "warnings": warnings})
        return self._json(
            200,
            {
                "ok": True,
                "meta": last_meta,
                "images": all_images,
                "batch_count": batch,
                "seeds": batch_seeds,
                "warnings": warnings,
                "used_refs": list(last_meta.get("used_refs") or []),
            },
        )

    @queued_ai_job
    def _img2img(self) -> None:
        """Ảnh → ảnh: giữ chủ thể của ảnh nguồn."""
        body = self._read_json()
        warnings: list[str] = []
        encoded = body.get("image_base64") or (body.get("images_base64") or [None])[0]
        if not encoded:
            return self._json(400, {"error": "Chưa có ảnh nguồn"})
        if not comfy_ok():
            return self._json(503, {"error": "ComfyUI chưa chạy. Mở ComfyUI trước (thường http://127.0.0.1:8188)."})

        style_id = body.get("style_id") or cfg().get("default_style")
        extra_prompt = (body.get("prompt") or "").strip()
        source_prompt = (body.get("source_prompt") or "").strip()
        original_prompt = extra_prompt
        creative = str(body.get("creative_mode") or "").strip().lower()
        # UI đơn giản: cho phép prompt trống — chỉ ảnh nguồn.
        # Nếu user vẫn gửi alias ngắn (rim/bj) thì mở recipe như cũ.
        act_alias = ""
        act_neg = ""
        if creative != "after_scene" and extra_prompt:
            extra_prompt, act_neg, act_alias = expand_i2i_act_prompt(extra_prompt)
        i2i_staged: list[str] = []  # file tạm trong ComfyUI/input (ảnh mặt, ảnh neo), xoá khi xong
        def cleanup_i2i_anchor() -> None:
            for name in i2i_staged:
                try:
                    (resolve_comfy_input_dir() / name).unlink(missing_ok=True)
                except Exception:
                    pass
        try:
            encoded_value = str(encoded)
            if "," in encoded_value:
                _, encoded_value = encoded_value.split(",", 1)
            raw_source = base64.b64decode(encoded_value)
            if not source_prompt and raw_source[:8] == b"\x89PNG\r\n\x1a\n":
                source_prompt = (extract_prompt_from_png(raw_source).get("prompt") or "").strip()
            # Do not silently promote old PNG metadata into the new prompt.
            # Metadata often contains tags such as 1girl/2girls from an older
            # generation and can override the actual subjects in the source image.
            # The encoded source image remains the strongest Img2Img condition;
            # an explicit prompt from the user is still honored below.
            original_prompt = (body.get("prompt") or "").strip()
            scene_context = ""
            after_beats: list[str] = []
            if creative == "after_scene":
                # Hướng user (có thể tiếng Việt) là thay đổi CHÍNH — dịch EN, đưa lên đầu.
                # Không nhét "same outfit", không txt2img (txt2img = random góc, mất ảnh nguồn).
                action_en = ensure_en_prompt(original_prompt, warnings)
                if not action_en:
                    try:
                        scene_context, _ = vision_caption(raw_source, mime="image/png")
                        action_en = plan_after_scene_prompt(scene_context, source_prompt)
                    except Exception as e:
                        warnings.append(f"Không đọc/lập cảnh tiếp bằng model local ({_short(e, 120)}) — dùng hướng mặc định.")
                        action_en = (
                            "next chronological moment, clearly changed action and expression, "
                            "same person and location, keep the source camera distance"
                        )
                extra_prompt = action_en
            style_conf = styles().get(style_id) or {}
            # Style tắt khoá danh tính bằng cờ (thay cho so style_id cứng).
            lock_character = False  # khoá nhân vật đã bỏ 06/12/2026
            lock_nam = bool(body.get("lock_nam") or body.get("lock_male")) and style_id != "__none__"
            main_char = characters().get("main_character") or {}
            style_engine = ((styles().get(style_id) or {}).get("engine") or "").strip()
            qwen_identity_profile = qwen_character_profile() if style_engine == "qwen_image21" else {}
            # Qwen edit: ảnh nguồn = identity. Không nhét dump photoreal/1girl làm "change"
            # (trước đó prompt trống + khóa LA → model vẽ lại người khác, lệch nguồn).
            identity_for_qwen = ""
            if style_engine == "qwen_image21":
                # Ảnh nguồn + prompt khóa LA + prompt đổi (nếu có). Không bỏ lock.
                stripped_tags = []
                cast_neg = ""
                merged_prompt = (extra_prompt or "").strip()
                if lock_character:
                    identity_for_qwen = qwen_identity_profile["minimal_text"]
                char_prompt = identity_for_qwen
            elif lock_character:
                merged_prompt, char_prompt, stripped_tags, cast_neg = apply_character_lock(
                    extra_prompt,
                    "main_character",
                    style_id=style_id,
                    instantid=False,
                    img2img=True,
                    lock_nam=lock_nam,
                )
                # Tóc the character chỉ gắn cho nữ, không đè tóc nam trong ảnh nguồn.
                hair_emphasis = "the woman has (wavy chestnut brown hair:1.3)"
                merged_prompt = deduplicate_prompt_tags(f"{merged_prompt}, {hair_emphasis}")
            else:
                char_prompt = ""
                stripped_tags = []
                cast_neg = ""
                merged_prompt = deduplicate_prompt_tags(extra_prompt) if extra_prompt else ""
                merged_prompt, cast_neg = apply_cast_guard(
                    merged_prompt, img2img=True, lock_nam=lock_nam
                )
            if style_engine != "qwen_image21" and lock_nam:
                male = ((characters().get("nam") or {}).get("prompt") or "").strip()
                if male:
                    merged_prompt = deduplicate_prompt_tags(f"{merged_prompt}, {male}")
                merged_prompt, more_neg = apply_cast_guard(
                    merged_prompt, img2img=True, lock_nam=True
                )
                if more_neg:
                    cast_neg = deduplicate_prompt_tags(", ".join(x for x in (cast_neg, more_neg) if x))
            user_negative = (body.get("negative") or "").strip()
            identity_negative = (
                (main_char.get("negative_extra") or "").strip()
                if lock_character and style_engine != "qwen_image21" else ""
            )
            if lock_character:
                identity_negative = filter_couple_safe_neg(identity_negative)
            hair_negative = (
                "(blonde hair:1.4), (blond hair:1.4), (yellow hair:1.4), (golden hair:1.3), (platinum blonde:1.3)"
            ) if lock_character else ""
            multi_subject_negative = (
                "duplicate the character, cloned face on the man, all female group, female replacing male, "
                "2girls, extra woman"
            ) if lock_character else ""
            clothing_neg = ""
            negative_parts = [
                user_negative,
                act_neg,
                identity_negative,
                hair_negative,
                multi_subject_negative,
                cast_neg,
                clothing_neg,
            ]
            locked_negative = deduplicate_prompt_tags(", ".join(p for p in negative_parts if p))
            is_qwen_style = style_engine == "qwen_image21"
            face_swap_on = parse_face_swap_flag(body)
            # Ref danh tính: client gửi ref_images → dùng đúng; không gửi → mặc định cũ (theo cờ style).
            requested_refs = requested_qwen_refs(body)
            face_ref_list: list[str] | None = None
            if is_qwen_style:
                face_ref_list = resolve_qwen_ref_names(
                    requested_refs, style=style_conf, lock_character=lock_character,
                )
            face_ref_file: str | None = None
            if body.get("face_ref_base64"):
                if not is_qwen_style:
                    warnings.append("Ảnh khuôn mặt chỉ dùng được với style Qwen 2.1 — style này bỏ qua ảnh mặt.")
                else:
                    face_ref_file = stage_face_ref(body)
                    if face_ref_file:
                        i2i_staged.append(face_ref_file)
                        if requested_refs is None:
                            face_ref_list = []  # chỉ dùng ảnh mặt tự tải, không trộn ref mặc định
            source_name = stage_base64_image(encoded)
            i2i_anchor_ref = ""
            if is_qwen_style and body.get("anchor_image"):
                try:
                    i2i_anchor_ref = stage_base64_image(str(body.get("anchor_image")))
                    i2i_staged.append(i2i_anchor_ref)
                except Exception as e:
                    cleanup_i2i_anchor()
                    return self._json(400, {"error": f"Ảnh neo không hợp lệ: {e}"})
            # Chế độ sửa Qwen: body qwen_edit_mode ("vae" | "native"), không có → theo style.
            i2i_edit_mode: str | None = None
            if is_qwen_style:
                raw_mode = str(body.get("qwen_edit_mode") or "").strip().lower()
                if raw_mode in {"vae", "native", "legacy_vae"}:
                    i2i_edit_mode = raw_mode
                elif raw_mode:
                    warnings.append(f"qwen_edit_mode '{_short(raw_mode, 20)}' không hợp lệ — dùng mặc định của style.")
                if not i2i_edit_mode:
                    i2i_edit_mode = str(style_conf.get("qwen_edit_mode") or "vae").strip().lower()
                    if i2i_edit_mode not in {"vae", "native", "legacy_vae"}:
                        i2i_edit_mode = "vae"
            raw_denoise = body.get("denoise")
            try:
                f_denoise = float(raw_denoise) if raw_denoise is not None else None
            except (TypeError, ValueError):
                f_denoise = None
            if f_denoise is not None and f_denoise == f_denoise:  # bỏ NaN
                # Người dùng gửi denoise → TÔN TRỌNG (0.05–1.0), không ép sàn.
                denoise = max(0.05, min(f_denoise, 1.0))
            else:
                # Mặc định khi client không gửi: đọc cờ style, fallback giá trị cũ theo engine.
                if creative == "after_scene":
                    denoise = float(style_conf.get("i2i_denoise_after_scene") or (0.82 if is_qwen_style else 0.78))
                else:
                    denoise = float(style_conf.get("i2i_denoise_default") or (0.62 if is_qwen_style else 0.28))
                if i2i_anchor_ref and style_conf.get("qwen_anchor_min_denoise"):
                    # Ảnh neo mặt cần đủ denoise để đổi được mặt.
                    denoise = max(denoise, float(style_conf["qwen_anchor_min_denoise"]))
                if creative == "after_scene":
                    floor = style_conf.get("i2i_after_scene_min_denoise")
                    denoise = max(denoise, float(floor) if floor else (0.80 if is_qwen_style else 0.72))
            try:
                batch = max(1, min(int(body.get("batch_count") or 1), 8))
            except (TypeError, ValueError):
                batch = 1
            seed0 = int(body.get("seed", -1))
            seeds = ([random.randint(1, 2**31 - 1) for _ in range(batch)]
                     if seed0 < 0 else [seed0 + i * 10007 for i in range(batch)])
            angles = CREATIVE_CAMERA_VARIATIONS if creative == "camera_set" else []
            if creative == "after_scene":
                raw_beats = body.get("beats") or body.get("grok_prompts") or []
                parsed_beats: list[str] = []
                if isinstance(raw_beats, list):
                    for b in raw_beats:
                        if isinstance(b, str) and b.strip():
                            parsed_beats.append(b.strip())
                        elif isinstance(b, dict):
                            t = str(b.get("prompt") or "").strip()
                            if t:
                                parsed_beats.append(t)
                after_beats = parsed_beats[:batch] if parsed_beats else action_beats(extra_prompt, batch)
            face_variation = str(body.get("face_variation") or "off").strip().lower()
            face_indexes = random.sample(range(len(CREATIVE_FACE_VARIATIONS)), min(batch, len(CREATIVE_FACE_VARIATIONS))) if face_variation == "natural" else []
        except Exception as e:
            cleanup_i2i_anchor()
            return self._json(400, {"error": str(e)})

        images = []
        last_meta = {}
        for i, seed in enumerate(seeds):
            angle = angles[i % len(angles)] if angles else ""
            face_note = CREATIVE_FACE_VARIATIONS[face_indexes[i % len(face_indexes)]] if face_indexes else ""
            beat = after_beats[i] if after_beats and i < len(after_beats) else ""
            # Tiếp cảnh: beat/hành động đứng ĐẦU prompt — CLIP ưu tiên token đầu.
            # Qwen: chỉ gửi câu thay đổi (ảnh nguồn đã giữ identity). Không ghép dump tags.
            if style_engine == "qwen_image21":
                prompt_for_image = (beat or merged_prompt or "").strip()
            elif creative == "after_scene" and beat:
                prompt_for_image = deduplicate_prompt_tags(
                    ", ".join(p for p in (beat, merged_prompt, face_note) if p)
                )
            else:
                prompt_for_image = deduplicate_prompt_tags(
                    ", ".join(p for p in (merged_prompt, face_note, angle) if p)
                )
            build_warnings: list[str] = []
            try:
                graph, meta = build_img2img_workflow(
                    style_id=style_id, prompt=prompt_for_image,
                    negative=locked_negative, seed=seed,
                    steps=body.get("steps"), denoise=denoise,
                    source_image=source_name, upscale=bool(body.get("upscale", False)),
                    identity_prompt=identity_for_qwen if style_engine == "qwen_image21" else None,
                    face_ref_images=face_ref_list if is_qwen_style else None,
                    qwen_edit_mode=i2i_edit_mode,
                    qwen_anchor_file=i2i_anchor_ref or None,
                    face_ref_file=face_ref_file,
                    warnings=build_warnings,
                    qwen_identity_locked=lock_character,
                    face_swap=face_swap_on,
                )
            except Exception:
                cleanup_i2i_anchor()
                raise
            for w in build_warnings:
                if w not in warnings:
                    warnings.append(w)
            meta.setdefault("used_refs", [])
            meta.setdefault("face_swap", None)
            meta["face_ref"] = bool(face_ref_file)
            meta["prompt_encoder_inputs"] = extract_prompt_encoder_inputs(graph)
            if creative == "after_scene":
                meta["after_scene_img2img"] = True
                meta["after_scene_beat"] = beat
            meta.update({
                "prompt_en": original_prompt,
                "prompt_vi": original_prompt if looks_vietnamese(original_prompt) else "",
                "prompt_merged": prompt_for_image,
                "prompt_expanded": extra_prompt,
                "act_alias": act_alias,
                "source_prompt": source_prompt or original_prompt,
                "creative_mode": creative,
                "creative_angle": angle,
                # Qwen edit native luôn denoise=1.0 trong graph; UI denoise chỉ cho Anima/SDXL.
                "denoise": meta.get("denoise", denoise) if meta.get("qwen_edit") else denoise,
                "character_id": "main_character" if lock_character else None,
                "lock_character": lock_character,
                "lock_nam": lock_nam,
                "character_prompt": char_prompt,
                "identity_stripped": stripped_tags,
                "batch_index": i + 1,
                "batch_count": batch,
                "batch_seeds": seeds,
            })
            try:
                job = queue_and_wait(graph)
            except Exception:
                cleanup_i2i_anchor()
                raise
            if i == len(seeds) - 1:
                cleanup_i2i_anchor()
            images.extend(save_job_images(job, meta))
            last_meta = meta
        if not images:
            return self._json(500, {"error": "ComfyUI chạy xong nhưng không có ảnh output", "warnings": warnings})
        return self._json(200, {
            "ok": True, "meta": last_meta, "images": images, "batch_count": batch, "seeds": seeds,
            "warnings": warnings, "used_refs": list(last_meta.get("used_refs") or []),
        })

    @queued_ai_job
    def _upscale(self) -> None:
        body = self._read_json()
        filename = (body.get("filename") or "").strip()
        if not filename:
            return self._json(400, {"error": "Thiếu filename ảnh cần upscale"})
        if not comfy_ok():
            return self._json(
                503,
                {"error": "ComfyUI chưa chạy. Mở ComfyUI trước (thường http://127.0.0.1:8188)."},
            )
        try:
            result = upscale_existing_file(filename)
        except FileNotFoundError as e:
            return self._json(404, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": f"Upscale lỗi: {e}"})
        return self._json(
            200,
            {
                "ok": True,
                "meta": result["meta"],
                "images": result["images"],
            },
        )

    @queued_ai_job
    def _beautify(self) -> None:
        """✨ Làm đẹp: phóng 1,5× + sampler nhẹ + FaceDetailer mặt + detailer tay → <ảnh>_lamdep.png."""
        body = self._read_json()
        filename = (body.get("filename") or "").strip()
        if not filename:
            return self._json(400, {"error": "Thiếu filename ảnh cần làm đẹp"})
        if not comfy_ok():
            return self._json(
                503,
                {"error": "ComfyUI chưa chạy. Mở ComfyUI trước (thường http://127.0.0.1:8188)."},
            )
        try:
            result = beautify_existing_file(filename, style_override=(body.get("style_id") or None))
        except FileNotFoundError as e:
            return self._json(404, {"error": str(e)})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except ComfyRejectedError:
            raise
        except Exception as e:
            return self._json(500, {"error": f"Làm đẹp lỗi: {e}"})
        return self._json(
            200,
            {
                "ok": True,
                "meta": result["meta"],
                "images": result["images"],
                "seconds": result["seconds"],
            },
        )

    @queued_ai_job
    def _i2v(self) -> None:
        body = self._read_json()
        filename = (body.get("filename") or "").strip()
        if not filename:
            return self._json(400, {"error": "Thiếu filename ảnh cần làm clip"})
        if not comfy_ok():
            return self._json(
                503,
                {"error": "ComfyUI chưa chạy. Mở ComfyUI trước (thường http://127.0.0.1:8188)."},
            )
        try:
            duration_sec = int(body.get("duration_sec") or body.get("duration") or 3)
        except (TypeError, ValueError):
            return self._json(400, {"error": "duration_sec không hợp lệ"})
        motion = body.get("motion_prompt") or body.get("prompt")
        seed_raw = body.get("seed")
        try:
            seed = int(seed_raw) if seed_raw is not None else -1
        except (TypeError, ValueError):
            seed = -1
        fast_mode = bool(body.get("fast_mode", True))
        engine = (body.get("engine") or "h3").lower().strip()
        print(f"[studio] /api/i2v: engine={engine}, file={filename}, dur={duration_sec}s, fast_mode={fast_mode}", flush=True)
        try:
            if engine == "wan":
                result = i2v_existing_file(
                    filename,
                    duration_sec=duration_sec,
                    motion_prompt=motion,
                    seed=seed,
                    fast_mode=fast_mode,
                )
            else:
                result = h3_existing_file(
                    filename,
                    duration_sec=duration_sec,
                    motion_prompt=motion,
                    seed=seed,
                )
        except FileNotFoundError as e:
            return self._json(404, {"error": str(e)})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": f"I2V lỗi: {e}"})
        return self._json(
            200,
            {
                "ok": True,
                "meta": result["meta"],
                "clips": result["clips"],
            },
        )

    def _open_output(self) -> None:
        try:
            OUT_DIR.mkdir(exist_ok=True)
            os.startfile(str(OUT_DIR))  # noqa: S606 — Windows Explorer
            return self._json(200, {"ok": True, "path": str(OUT_DIR)})
        except Exception as e:
            return self._json(500, {"error": f"Không mở được thư mục: {e}"})

    def _clear_queue(self) -> None:
        if not comfy_ok():
            return self._json(503, {"error": "ComfyUI chưa chạy"})
        before = {"running": 0, "pending": 0}
        after = {"running": 0, "pending": 0}
        try:
            q = comfy("/queue", timeout=10) or {}
            before = {
                "running": len(q.get("queue_running") or []),
                "pending": len(q.get("queue_pending") or []),
            }
        except Exception:
            pass
        errors: list[str] = []
        # ngắt job đang chạy
        try:
            comfy("/interrupt", method="POST", data={}, timeout=10)
        except Exception as e:
            errors.append(f"interrupt: {e}")
        # xoá hàng chờ
        try:
            comfy("/queue", method="POST", data={"clear": True}, timeout=10)
        except Exception as e:
            errors.append(f"clear: {e}")
        time.sleep(0.4)
        try:
            q2 = comfy("/queue", timeout=10) or {}
            after = {
                "running": len(q2.get("queue_running") or []),
                "pending": len(q2.get("queue_pending") or []),
            }
        except Exception:
            pass
        return self._json(
            200,
            {
                "ok": True,
                "before": before,
                "after": after,
                "errors": errors,
            },
        )

    def _free_ram(self) -> None:
        """Unload models via Comfy /free — KHÔNG kill process (kill làm tab Tạo ảnh timeout)."""
        try:
            if not comfy_ok():
                return self._json(
                    503,
                    {
                        "error": "ComfyUI chưa chạy — không xả được VRAM. Bấm Khởi động ComfyUI trước.",
                    },
                )
            comfy("/free", method="POST", data={"unload_models": True, "free_memory": True}, timeout=30)
            return self._json(
                200,
                {
                    "ok": True,
                    "message": "Đã unload model / xả VRAM qua ComfyUI (giữ process 8188).",
                },
            )
        except Exception as e:
            return self._json(500, {"error": f"Lỗi xả RAM: {e}"})

    def _start_comfy(self) -> None:
        try:
            if comfy_ok():
                return self._json(200, {"ok": True, "message": "ComfyUI đã đang chạy trên cổng 8188!"})
            bat = (COMFY_DIR / "start_comfyui.bat")
            if not bat.exists():
                return self._json(404, {"error": f"Không tìm thấy {bat}"})
            import subprocess
            subprocess.Popen(["cmd.exe", "/c", str(bat)], cwd=str(bat.parent))
            return self._json(200, {"ok": True, "message": "Đang khởi động ComfyUI (cổng 8188)... Đợi ~5 giây ComfyUI sẽ online."})
        except Exception as e:
            return self._json(500, {"error": f"Lỗi khởi động ComfyUI: {e}"})

    @queued_ai_job
    def _translate(self) -> None:
        body = self._read_json()
        prompt_en = (body.get("prompt") or "").strip()
        prompt_vi = (body.get("prompt_vi") or "").strip()
        if not prompt_vi and not prompt_en and not body.get("character_id"):
            return self._json(400, {"error": "Chưa có chữ để ghép/dịch"})
        translated = ""
        merged = prompt_en
        style_id = body.get("style_id") or cfg().get("default_style")
        character_id = None
        if body.get("character_id") and body.get("character_id") != "main_character":
            character_id = str(body.get("character_id")).strip()
        use_instantid = bool(body.get("instantid") or body.get("instant_id"))
        try:
            if prompt_vi:
                if not ollama_ok():
                    return self._json(503, {"error": "Ollama chưa chạy"})
                merged, translated = merge_prompt(
                    prompt_en, prompt_vi,
                    locked_character_profile=character_lock_profile(character_id, style_id),
                )
            if character_id and not prompt_vi:
                merged, char_prompt, stripped_tags, cast_neg = apply_character_lock(
                    merged, character_id, style_id=style_id, instantid=use_instantid
                )
            else:
                char_prompt = character_lock_profile(character_id, style_id)
                stripped_tags, cast_neg = [], ""
        except Exception as e:
            return self._json(502, {"error": f"Không chỉnh được prompt bằng model local: {e}"})
        return self._json(
            200,
            {
                "ok": True,
                "translated": translated,
                "merged": merged,
                "character_id": character_id or "",
                "character_prompt": char_prompt,
                "identity_stripped": stripped_tags,
                "cast_negative": cast_neg,
                "instantid": use_instantid,
                "model": cfg().get("ollama_translate_model", "qwen3.5:4b"),
            },
        )

    @queued_ai_job
    def _image_to_prompt(self) -> None:
        body = self._read_json()
        raw_images = body.get("images_base64") or []
        if not isinstance(raw_images, list):
            raw_images = []
        if not raw_images and body.get("image_base64"):
            raw_images = [body.get("image_base64")]
        raw_images = [str(x) for x in raw_images if str(x).strip()][:4]
        if not raw_images:
            return self._json(400, {"error": "Thiếu ảnh"})
        use_vision = bool(body.get("use_vision", True))
        force_vision = bool(body.get("force_vision", False))
        analyses = []
        for idx, encoded in enumerate(raw_images, 1):
            b64 = encoded
            if "," in b64:
                header, b64 = b64.split(",", 1)
                mime = "image/png"
                if "image/jpeg" in header:
                    mime = "image/jpeg"
                elif "image/webp" in header:
                    mime = "image/webp"
            else:
                mime = body.get("mime") or "image/png"
            try:
                raw = base64.b64decode(b64)
            except Exception as e:
                analyses.append({"index": idx, "prompt": "", "negative": "", "source": "error", "error": f"Ảnh không hợp lệ: {e}"})
                continue
            extracted = extract_prompt_from_png(raw) if mime == "image/png" or raw[:8] == b"\x89PNG\r\n\x1a\n" else {
                "prompt": "", "negative": "", "source": "none", "raw_keys": []
            }
            vision_prompt = ""
            vision_error = ""
            vision_provider = ""
            need_vision = use_vision and (force_vision or not extracted.get("prompt"))
            if need_vision:
                try:
                    vision_prompt, vision_provider = vision_caption(raw, mime=mime)
                except Exception as e:
                    vision_error = str(e)
            prompt = vision_prompt if force_vision and vision_prompt else (extracted.get("prompt") or vision_prompt)
            analyses.append({
                "index": idx,
                "prompt": prompt,
                "negative": extracted.get("negative") or "",
                "extracted": extracted,
                "vision_prompt": vision_prompt,
                "vision_provider": vision_provider,
                "vision_error": vision_error,
            })
        first = analyses[0] if analyses else {}
        combined = "\n\n".join(
            f"[Tấm {item['index']}] {item.get('prompt', '')}" for item in analyses if item.get("prompt")
        )
        return self._json(
            200,
            {
                "ok": True,
                "prompt": combined or first.get("prompt", ""),
                "negative": first.get("negative", ""),
                "extracted": first.get("extracted", {}),
                "vision_prompt": first.get("vision_prompt", ""),
                "vision_provider": first.get("vision_provider", ""),
                "vision_error": first.get("vision_error", ""),
                "analyses": analyses,
            },
        )

    def _fetch_image(self) -> None:
        """Tải ảnh từ URL kéo thả về dạng data URL để hiện ngay trong Studio."""
        body = self._read_json()
        url = str(body.get("url") or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return self._json(400, {"error": "URL ảnh không hợp lệ"})
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (ComfyPromptStudio)"},
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                content_type = (r.headers.get("Content-Type") or "").split(";", 1)[0].lower()
                raw = r.read(50 * 1024 * 1024 + 1)
                final_url = r.geturl()
            if len(raw) > 50 * 1024 * 1024:
                return self._json(413, {"error": "Ảnh quá lớn (giới hạn 50MB)"})
            suffix = Path(urllib.parse.urlparse(final_url).path).suffix.lower()
            if not content_type.startswith("image/"):
                if suffix in (".jpg", ".jpeg"):
                    content_type = "image/jpeg"
                elif suffix == ".webp":
                    content_type = "image/webp"
                elif suffix == ".gif":
                    content_type = "image/gif"
                elif suffix == ".png":
                    content_type = "image/png"
            if not content_type.startswith("image/"):
                return self._json(415, {"error": "URL kéo vào không trả về file ảnh trực tiếp"})
            encoded = base64.b64encode(raw).decode("ascii")
            return self._json(200, {
                "ok": True,
                "data_url": f"data:{content_type};base64,{encoded}",
                "url": final_url,
            })
        except Exception as e:
            return self._json(502, {"error": f"Không tải được ảnh từ web: {e}"})

    @queued_ai_job
    def _read_link(self) -> None:
        """Đọc link ảnh/video hoặc trang có metadata OpenGraph/JSON prompt."""
        body = self._read_json()
        url = str(body.get("url") or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return self._json(400, {"error": "Link phải bắt đầu bằng http:// hoặc https://"})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ComfyPromptStudio/2.1"})
            with urllib.request.urlopen(req, timeout=20) as r:
                content_type = (r.headers.get("Content-Type") or "").lower()
                raw = r.read(50 * 1024 * 1024 + 1)
                final_url = r.geturl()
            if len(raw) > 50 * 1024 * 1024:
                return self._json(413, {"error": "File/link quá lớn (giới hạn 50MB)"})
        except Exception as e:
            return self._json(502, {"error": f"Không đọc được link: {e}"})

        is_image = content_type.startswith("image/") or Path(parsed.path).suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
        is_video = content_type.startswith("video/") or Path(parsed.path).suffix.lower() in (".mp4", ".webm", ".mov", ".mkv")
        if is_image:
            try:
                prompt, provider = vision_caption(raw, mime=content_type or "image/png")
            except Exception as e:
                return self._json(502, {"error": f"Vision không đọc được ảnh trong link: {e}"})
            return self._json(200, {
                "ok": True, "kind": "image", "url": final_url,
                "prompt": prompt, "negative": "", "vision_provider": provider,
                "media": [{"kind": "image", "url": final_url}],
            })

        text = raw.decode("utf-8", errors="replace") if ("html" in content_type or not is_video) else ""
        title_match = re.search(r"<title[^>]*>([\s\S]*?)</title>", text, re.I)
        title = html.unescape(re.sub(r"\s+", " ", title_match.group(1)).strip()) if title_match else ""
        def meta_value(pattern: str) -> str:
            m = re.search(pattern, text, re.I)
            if not m:
                return ""
            value = next((g for g in m.groups() if g), "")
            return html.unescape(re.sub(r"\s+", " ", value).strip())
        description = meta_value(r'<meta[^>]+(?:property|name)=["\'](?:og:description|description|twitter:description)["\'][^>]+content=["\']([^"\']*)')
        prompt_hint = meta_value(r'(?:["\']prompt["\']\s*[:=]\s*["\']([^"\']+))|(?:<meta[^>]+(?:property|name)=["\']prompt["\'][^>]+content=["\']([^"\']*)')
        prompt_hint = prompt_hint or description or title
        prompt_hint = re.sub(r"<[^>]+>", " ", prompt_hint).strip()
        media = []
        for attr, kind in (("og:image", "image"), ("og:video", "video")):
            value = meta_value(r'<meta[^>]+(?:property|name)=["\']' + re.escape(attr) + r'["\'][^>]+content=["\']([^"\']*)')
            if value:
                media.append({"kind": kind, "url": urllib.parse.urljoin(final_url, value)})

        frame_prompt = ""
        frame_provider = ""
        if is_video and raw:
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                try:
                    with tempfile.TemporaryDirectory(prefix="cps_link_") as td:
                        source = Path(td) / "source_video"
                        source.write_bytes(raw)
                        frame = subprocess.run(
                            [ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", "1", "-i", str(source), "-frames:v", "1", "-f", "image2", "pipe:1"],
                            capture_output=True, timeout=45, check=True,
                        ).stdout
                    if frame:
                        frame_prompt, frame_provider = vision_caption(frame, mime="image/jpeg")
                except Exception:
                    pass
        prompt = frame_prompt or prompt_hint
        return self._json(200, {
            "ok": True, "kind": "video" if is_video else "page", "url": final_url,
            "title": title, "description": description, "prompt": prompt,
            "negative": "", "vision_provider": frame_provider,
            "media": media or ([{"kind": "video", "url": final_url}] if is_video else []),
            "note": "Đã phân tích frame đại diện của video" if frame_prompt else ("Đọc metadata/title của link; không tìm thấy frame để Vision" if is_video else "Đọc metadata của trang"),
        })

    def _favorite(self) -> None:
        body = self._read_json()
        filename = (body.get("filename") or "").strip()
        if not filename:
            return self._json(400, {"error": "Thiếu filename"})
        fav_val = bool(body.get("favorite", True))

        target_path = None
        name = Path(filename).name
        if (OUT_DIR / name).is_file():
            target_path = OUT_DIR / name
        elif (CLIPS_DIR / name).is_file():
            target_path = CLIPS_DIR / name
        elif (OUT_DIR / "clips" / name).is_file():
            target_path = OUT_DIR / "clips" / name
        else:
            cand = (OUT_DIR / filename).resolve()
            if str(cand).startswith(str(OUT_DIR.resolve())) and cand.is_file():
                target_path = cand

        if not target_path:
            return self._json(404, {"error": f"Không tìm thấy file: {filename}"})

        mp = Path(str(target_path) + ".json")
        meta: dict = {}
        if mp.exists():
            try:
                meta = load_json(mp)
            except Exception:
                meta = {}
        meta["favorite"] = fav_val
        save_json(mp, meta)
        return self._json(200, {"ok": True, "filename": filename, "favorite": fav_val})

    def _delete(self) -> None:
        body = self._read_json()
        filename = (body.get("filename") or "").strip()
        if not filename:
            return self._json(400, {"error": "Thiếu filename"})

        target_path = None
        name = Path(filename).name
        if (OUT_DIR / name).is_file():
            target_path = OUT_DIR / name
        elif (CLIPS_DIR / name).is_file():
            target_path = CLIPS_DIR / name
        elif (OUT_DIR / "clips" / name).is_file():
            target_path = OUT_DIR / "clips" / name
        else:
            cand = (OUT_DIR / filename).resolve()
            if str(cand).startswith(str(OUT_DIR.resolve())) and cand.is_file():
                target_path = cand

        if not target_path:
            return self._json(404, {"error": f"Không tìm thấy file: {filename}"})

        try:
            target_path.unlink(missing_ok=True)
            mp = Path(str(target_path) + ".json")
            mp.unlink(missing_ok=True)
            return self._json(200, {"ok": True, "filename": filename, "deleted": True})
        except Exception as e:
            return self._json(500, {"error": f"Không thể xóa file: {e}"})

    @queued_ai_job
    def _develop_grok(self) -> None:
        """Grok chỉ viết prompt (OAuth). Ảnh vẫn gen Comfy."""
        body = self._read_json()
        direction = str(body.get("prompt") or body.get("direction") or "").strip()
        source_prompt = str(body.get("source_prompt") or "").strip()
        mode = str(body.get("creative_mode") or body.get("mode") or "after_scene").strip().lower()
        try:
            batch = max(1, min(int(body.get("batch_count") or body.get("count") or 4), 8))
        except (TypeError, ValueError):
            batch = 4
        if not direction and mode != "camera_set":
            return self._json(400, {"error": "Ghi hướng để Grok viết prompt (vd: đổi góc máy, thêm mưa)"})
        try:
            variants = grok_plan_prompts(
                direction=direction,
                mode=mode,
                count=batch,
                source_prompt=source_prompt,
            )
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "Grok viết prompt quá lâu"})
        except Exception as e:
            return self._json(502, {"error": f"Grok phụ prompt lỗi: {e}"})
        return self._json(
            200,
            {
                "ok": True,
                "engine": "grok_prompt",
                "direction": direction,
                "mode": mode,
                "variants": variants,
                "prompts": [v["prompt"] for v in variants],
            },
        )

    @queued_ai_job
    def _develop_variants(self) -> None:
        """Viết vài hướng prompt từ ảnh đã gen (metadata + optional vision)."""
        body = self._read_json()
        base_prompt = (
            body.get("prompt")
            or body.get("source_prompt")
            or body.get("prompt_en")
            or body.get("positive")
            or ""
        )
        base_prompt = str(base_prompt).strip()
        direction = str(body.get("direction") or body.get("brief") or "").strip()
        filename = str(body.get("filename") or "").strip()
        encoded = body.get("image_base64") or (body.get("images_base64") or [None])[0]
        use_vision = bool(body.get("use_vision", True))
        try:
            count = int(body.get("count") or 4)
        except (TypeError, ValueError):
            count = 4

        scene_caption = ""
        if use_vision and (encoded or filename):
            try:
                raw = b""
                mime = "image/png"
                if encoded:
                    enc = str(encoded)
                    if "," in enc:
                        header, enc = enc.split(",", 1)
                        if "jpeg" in header or "jpg" in header:
                            mime = "image/jpeg"
                        elif "webp" in header:
                            mime = "image/webp"
                    raw = base64.b64decode(enc)
                elif filename:
                    safe = Path(filename).name
                    path = OUT_DIR / safe
                    if not path.exists():
                        return self._json(404, {"error": f"Không thấy ảnh: {safe}"})
                    raw = path.read_bytes()
                    if not base_prompt:
                        meta_path = Path(str(path) + ".json")
                        if meta_path.exists():
                            try:
                                meta = load_json(meta_path)
                                base_prompt = (
                                    meta.get("prompt_en")
                                    or meta.get("source_prompt")
                                    or meta.get("prompt_merged")
                                    or meta.get("positive")
                                    or ""
                                )
                                base_prompt = str(base_prompt).strip()
                            except Exception:
                                pass
                if raw:
                    scene_caption, _provider = vision_caption(raw, mime=mime)
            except Exception as e:
                # Vision optional — vẫn viết biến thể từ prompt gốc.
                scene_caption = ""
                print(f"[studio] develop-variants vision skip: {e}", flush=True)

        if not base_prompt and not scene_caption and not direction:
            return self._json(
                400,
                {"error": "Cần prompt từ ảnh (metadata) hoặc hướng viết thêm để sinh biến thể"},
            )
        try:
            variants = plan_prompt_variants(
                base_prompt or scene_caption,
                direction=direction,
                count=count,
                scene_caption=scene_caption,
            )
        except Exception as e:
            return self._json(502, {"error": str(e)})
        return self._json(
            200,
            {
                "ok": True,
                "base_prompt": base_prompt,
                "scene_caption": scene_caption,
                "direction": direction,
                "variants": variants,
            },
        )

    @queued_ai_job
    def _enhance_prompt(self) -> None:
        body = self._read_json()
        prompt = (body.get("prompt") or "").strip()
        prompt_vi = (body.get("prompt_vi") or "").strip()
        if not prompt and not prompt_vi:
            return self._json(400, {"error": "Chưa có prompt để làm giàu"})
        if not ollama_ok():
            return self._json(503, {"error": "Ollama chưa chạy (cần Ollama để AI Enhance)"})

        conf = cfg()
        base = conf.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
        model = conf.get("ollama_translate_model", "qwen3.5:4b")

        text_to_enhance = (
            f"Vietnamese: {prompt_vi}\nEnglish: {prompt}"
            if (prompt_vi and prompt)
            else (prompt_vi or prompt)
        )
        system = (
            "You are an expert AI prompt enhancer for photographic and artistic image generation (ComfyUI / SDXL / Anima).\n"
            "Your task: polish the user's prompt without changing its meaning. Add only technical visual descriptors compatible with what the user already said:\n"
            "- Lighting (e.g. cinematic rim lighting, soft natural window light, warm volumetric rays, moody shadows)\n"
            "- Camera & Lens (e.g. shot on 85mm f/1.4, shallow depth of field, subtle film grain, 8k resolution)\n"
            "- Texture & Details (e.g. natural skin pores, realistic fabric folds, delicate hair strands)\n"
            "- Environment & Atmosphere (e.g. cozy ambient, elegant background bokeh)\n"
            "RULES:\n"
            "1. Keep ALL original characters, people, clothing, actions and locations intact.\n"
            "2. NEVER invent a person, garment, object, location, pose, body feature, or story not present in the user's prompt.\n"
            "3. Output ONLY comma-separated English tags/phrases. No markdown, no quotes, no conversational text.\n"
            "4. Keep the original tags and add only a small number of compatible camera, lighting and texture tags. Under 100 words."
        )
        payload = {
            "model": model,
            "stream": False,
            "think": False,
            "options": {"temperature": 0.1, "num_predict": 220},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": f"Polish this prompt conservatively. Preserve every concrete fact; add only compatible camera, lighting and texture tags:\n{text_to_enhance}\n\nTags:"},
            ],
        }
        try:
            req = urllib.request.Request(
                base + "/api/chat",
                data=json.dumps(ollama_tune(payload)).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
            out = ((data.get("message") or {}).get("content") or "").strip()
            out = re.sub(r"<think>[\s\S]*?</think>", "", out, flags=re.I)
            out = re.sub(r"^```(?:\w+)?\s*", "", out)
            out = re.sub(r"\s*```$", "", out)
            out = out.strip().strip('"').strip("'")
            if any(re.search(pat, out, re.I) for pat in [r"no tags were generated", r"as an ai assistant", r"i cannot generate", r"cannot fulfill"]):
                return self._json(422, {"error": "Ollama từ chối mở rộng vì dính bộ lọc từ ngữ nhạy cảm. Bạn có thể nhập trực tiếp ở ô Tiếng Việt."})
            return self._json(200, {"ok": True, "enhanced": out})
        except Exception as e:
            return self._json(500, {"error": f"Lỗi gọi Ollama enhance: {e}"})

    def _save_project(self) -> None:
        body = self._read_json()
        name = re.sub(r"[^\w\- áàạảãâầấậẩẫăằắặẳẵđèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹ]+", "", str(body.get("name") or "Dự án mới")).strip()[:80]
        if not name:
            name = "Dự án mới"
        project_id = str(body.get("id") or uuid.uuid4().hex[:12])
        project_id = re.sub(r"[^a-zA-Z0-9_-]", "", project_id)[:40] or uuid.uuid4().hex[:12]
        data = {k: body.get(k) for k in ("name", "prompt", "prompt_vi", "negative", "style_id", "size", "batch_count", "seed", "lock_character", "items", "notes")}
        data.update({"name": name, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "id": project_id})
        save_json(PROJECTS_DIR / f"{project_id}.json", data)
        return self._json(200, {"ok": True, "project": data})

    def _delete_project(self) -> None:
        project_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(self._read_json().get("id") or ""))
        path = PROJECTS_DIR / f"{project_id}.json"
        if path.exists():
            path.unlink()
        return self._json(200, {"ok": True})

    def _save_recipe(self) -> None:
        body = self._read_json()
        recipes = load_list(RECIPES_PATH)
        recipe = {k: body.get(k) for k in ("id", "name", "prompt", "prompt_vi", "negative", "style_id", "size", "batch_count", "lock_character")}
        recipe["name"] = str(recipe.get("name") or "Preset mới")[:80]
        recipe["id"] = str(recipe.get("id") or uuid.uuid4().hex[:12])
        recipes = [x for x in recipes if str(x.get("id")) != recipe["id"]]
        recipes.insert(0, recipe)
        save_list(RECIPES_PATH, recipes[:100])
        return self._json(200, {"ok": True, "recipe": recipe, "recipes": recipes[:100]})

    def _delete_recipe(self) -> None:
        rid = str(self._read_json().get("id") or "")
        recipes = [x for x in load_list(RECIPES_PATH) if str(x.get("id")) != rid]
        save_list(RECIPES_PATH, recipes)
        return self._json(200, {"ok": True, "recipes": recipes})

    @queued_ai_job
    def _gpt_prompt(self) -> None:
        body = self._read_json()
        brief = str(body.get("brief") or "").strip()
        if not brief:
            return self._json(400, {"error": "Hãy nhập ý tưởng cần GPT phát triển."})
        instruction = (
            "You are a production prompt director for ComfyUI SDXL/Anima. "
            "Turn the user's brief into a precise image-generation prompt. Preserve every concrete detail; never invent adult content. "
            "Return exactly two lines, no markdown: PROMPT: comma-separated English visual tags\nNEGATIVE: comma-separated negative tags.\n\nBRIEF:\n" + brief
        )
        output = run_gpt_oauth(instruction)
        prompt_match = re.search(r"PROMPT\s*:\s*(.*?)(?=\n\s*NEGATIVE\s*:|$)", output, re.I | re.S)
        neg_match = re.search(r"NEGATIVE\s*:\s*(.*)$", output, re.I | re.S)
        prompt = (prompt_match.group(1) if prompt_match else output).strip()
        negative = (neg_match.group(1) if neg_match else "").strip()
        return self._json(200, {"ok": True, "prompt": prompt, "negative": negative, "raw": output})


def _lan_ips() -> list[str]:
    """IPv4 LAN (bỏ loopback) — để Mac/máy khác mở Studio."""
    ips: list[str] = []
    try:
        import socket

        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def main() -> None:
    ensure_comfy_running()
    conf = cfg()
    host = conf.get("host", "0.0.0.0")
    port = int(conf.get("port", 8765))
    httpd = ThreadingHTTPServer((host, port), Handler)
    print("=" * 56, flush=True)
    print("  ComfyPromptStudio", flush=True)
    print(f"  PC local:  http://127.0.0.1:{port}", flush=True)
    try:
        import socket
        print(f"  Mac (khuyên dùng): http://{socket.gethostname()}.local:{port}", flush=True)
    except Exception:
        pass
    for ip in _lan_ips():
        print(f"  Mac / LAN: http://{ip}:{port}", flush=True)
    if host in ("0.0.0.0", "::"):
        print(f"  Listen:    {host}:{port} (mở mạng LAN)", flush=True)
    print(f"  ComfyUI:   {conf.get('comfy_url')} (chỉ PC gọi, Mac không cần)", flush=True)
    print(f"  Comfy OK:  {comfy_ok()}", flush=True)
    print("=" * 56, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã tắt.", flush=True)


if __name__ == "__main__":
    main()
