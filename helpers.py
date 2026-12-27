import os
import re
import json
import math
import time
import base64
import shutil
import asyncio
import aiohttp
from PIL import Image, ImageDraw, ImageFont
from pyrogram.errors import FloodWait
from config import Config

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def human_size(size: int) -> str:
    if not size:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    val = float(size)
    while val >= 1024 and i < len(units) - 1:
        val /= 1024
        i += 1
    return f"{val:.2f} {units[i]}"


def format_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_timestamp(text: str) -> float | None:
    text = text.strip()
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return float(text)
    parts = text.split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        return None
    return None


def safe_filename(name: str) -> str:
    name = os.path.basename(name).strip()
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    return name or f"file_{int(time.time())}"


async def safe_edit(msg, text: str, reply_markup=None):
    try:
        await msg.edit_text(text, reply_markup=reply_markup, disable_web_page_preview=True)
    except FloodWait as e:
        await asyncio.sleep(getattr(e, "value", getattr(e, "x", 5)))
        try:
            await msg.edit_text(text, reply_markup=reply_markup, disable_web_page_preview=True)
        except Exception:
            pass
    except Exception:
        pass


async def progress_callback(current, total, msg, start_time, action, state):
    now = time.time()
    if current < total and (now - state["last"]) < 4.5:
        return
    if current == total and (now - state["last"]) < 1.0:
        return
    state["last"] = now

    elapsed = max(0.1, now - start_time)
    speed = current / elapsed
    pct = (current * 100 / total) if total else 0
    eta = ((total - current) / speed) if (total and speed > 0) else 0
    filled = int(pct // 10)
    bar = "█" * filled + "░" * (10 - filled)

    text = (
        f"**{action}**\n\n"
        f"`[{bar}] {pct:.1f}%`\n"
        f"📦 **Done:** `{human_size(current)}` / `{human_size(total)}`\n"
        f"⚡ **Speed:** `{human_size(int(speed))}/s`\n"
        f"⏳ **ETA:** `{format_time(eta)}`"
    )
    await safe_edit(msg, text)


async def run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return (
        proc.returncode,
        stdout.decode("utf-8", errors="ignore"),
        stderr.decode("utf-8", errors="ignore"),
    )


async def probe_video(file_path: str) -> dict:
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        file_path,
    ]
    rc, out, _ = await run_cmd(cmd)
    info = {
        "duration": 0.0,
        "width": 0,
        "height": 0,
        "vcodec": "",
        "acodec": "",
        "has_audio": False,
        "fps": 30.0,
        "attached_pic_idx": None,
        "size": os.path.getsize(file_path) if os.path.exists(file_path) else 0,
    }
    if rc != 0 or not out:
        return info
    try:
        data = json.loads(out)
        fmt = data.get("format", {})
        info["duration"] = float(fmt.get("duration") or 0.0)
        for st in data.get("streams", []):
            ctype = st.get("codec_type")
            disp = st.get("disposition", {})
            if ctype == "video":
                if disp.get("attached_pic") == 1:
                    info["attached_pic_idx"] = st.get("index")
                    continue
                if not info["vcodec"]:
                    info["vcodec"] = st.get("codec_name", "")
                    info["width"] = int(st.get("width") or 0)
                    info["height"] = int(st.get("height") or 0)
                    r_fps = st.get("r_frame_rate", "30/1")
                    if "/" in r_fps:
                        num, den = r_fps.split("/", 1)
                        if float(den) > 0:
                            val = float(num) / float(den)
                            if 1 <= val <= 120:
                                info["fps"] = round(val, 2)
            elif ctype == "audio" and not info["has_audio"]:
                info["has_audio"] = True
                info["acodec"] = st.get("codec_name", "")
    except Exception:
        pass
    return info


def prepare_telegram_thumb(src_path: str, dst_path: str) -> str:
    """Converts any image into <=320px, <=195KB JPEG required by Telegram."""
    with Image.open(src_path) as im:
        im = im.convert("RGB")
        im.thumbnail((320, 320), Image.Resampling.LANCZOS)
        quality = 92
        while quality >= 35:
            im.save(dst_path, "JPEG", quality=quality, optimize=True)
            if os.path.getsize(dst_path) <= 195 * 1024:
                break
            quality -= 10
    return dst_path


def convert_to_png_if_needed(src_path: str, out_dir: str) -> str:
    ext = os.path.splitext(src_path)[1].lower()
    if ext in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
        return src_path
    out = os.path.join(out_dir, "converted.png")
    with Image.open(src_path) as im:
        im.convert("RGBA").save(out, "PNG")
    return out


async def upload_image_to_host(file_path: str, host: str = "catbox") -> tuple[bool, str]:
    timeout = aiohttp.ClientTimeout(total=120)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            if host == "imgbb" and Config.IMGBB_API_KEY:
                with open(file_path, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode("utf-8")
                async with session.post(
                    "https://api.imgbb.com/1/upload",
                    data={"key": Config.IMGBB_API_KEY, "image": b64},
                ) as resp:
                    res = await resp.json()
                    if res.get("success"):
                        return True, res["data"]["url"]
                    return False, res.get("error", {}).get("message", "ImgBB upload failed")

            elif host == "litterbox":
                form = aiohttp.FormData()
                form.add_field("reqtype", "fileupload")
                form.add_field("time", "72h")
                form.add_field(
                    "fileToUpload",
                    open(file_path, "rb"),
                    filename=os.path.basename(file_path),
                )
                async with session.post("https://litterbox.catbox.moe/resources/internals/api.php", data=form) as resp:
                    txt = (await resp.text()).strip()
                    if txt.startswith("http"):
                        return True, txt
                    return False, txt

            elif host == "envs":
                form = aiohttp.FormData()
                form.add_field(
                    "file",
                    open(file_path, "rb"),
                    filename=os.path.basename(file_path),
                )
                async with session.post("https://envs.sh", data=form) as resp:
                    txt = (await resp.text()).strip()
                    if txt.startswith("http"):
                        return True, txt
                    return False, txt

            else:  # Default: catbox
                form = aiohttp.FormData()
                form.add_field("reqtype", "fileupload")
                form.add_field(
                    "fileToUpload",
                    open(file_path, "rb"),
                    filename=os.path.basename(file_path),
                )
                async with session.post("https://catbox.moe/user/api.php", data=form) as resp:
                    txt = (await resp.text()).strip()
                    if txt.startswith("http"):
                        return True, txt
                    # Auto fallback to envs.sh if catbox fails
                    return await upload_image_to_host(file_path, "envs")
    except Exception as e:
        return False, str(e)


def extract_youtube_id(url: str) -> str | None:
    patterns = [
        r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/|youtube\.com/embed/)([A-Za-z0-9_-]{11})",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


async def fetch_youtube_thumbnail(yt_id: str, out_path: str) -> bool:
    urls = [
        f"https://img.youtube.com/vi/{yt_id}/maxresdefault.jpg",
        f"https://img.youtube.com/vi/{yt_id}/sddefault.jpg",
        f"https://img.youtube.com/vi/{yt_id}/hqdefault.jpg",
    ]
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for u in urls:
            try:
                async with session.get(u) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        if len(data) > 2500:
                            with open(out_path, "wb") as f:
                                f.write(data)
                            return True
            except Exception:
                continue
    return False


async def generate_screenshot(
    video_path: str,
    timestamp: float,
    out_path: str,
    watermark: bool = True,
) -> bool:
    vf_filters = []
    if watermark:
        ts_label = format_time(timestamp).replace(":", r"\:")
        font_arg = f":fontfile={FONT_PATH}" if os.path.exists(FONT_PATH) else ""
        vf_filters.append(
            f"drawtext=text='{ts_label}'{font_arg}:fontcolor=white:fontsize=h/22:"
            f"box=1:boxcolor=black@0.65:boxborderw=8:x=w-tw-20:y=h-th-20"
        )

    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{timestamp:.3f}",
        "-i", video_path,
        "-vframes", "1",
        "-q:v", "2",
    ]
    if vf_filters:
        cmd.extend(["-vf", ",".join(vf_filters)])
    cmd.append(out_path)

    rc, _, _ = await run_cmd(cmd)
    return rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0


def build_grid_collage(
    image_paths: list[str],
    out_path: str,
    title: str,
    info: dict,
) -> str:
    n = len(image_paths)
    cols = 2 if n <= 4 else (3 if n <= 12 else 4)
    rows = math.ceil(n / cols)

    tile_w, tile_h = 640, 360
    padding = 14
    header_h = 95

    canvas_w = cols * tile_w + (cols + 1) * padding
    canvas_h = header_h + rows * tile_h + (rows + 1) * padding

    canvas = Image.new("RGB", (canvas_w, canvas_h), (18, 20, 26))
    draw = ImageDraw.Draw(canvas)

    try:
        font_title = ImageFont.truetype(FONT_PATH, 26)
        font_meta = ImageFont.truetype(FONT_PATH, 19)
    except Exception:
        font_title = ImageFont.load_default()
        font_meta = ImageFont.load_default()

    short_title = title if len(title) <= 68 else title[:65] + "..."
    meta_text = (
        f"Resolution: {info.get('width', 0)}x{info.get('height', 0)}   |   "
        f"Duration: {format_time(info.get('duration', 0))}   |   "
        f"Size: {human_size(info.get('size', 0))}   |   "
        f"Shots: {n}"
    )
    draw.text((padding + 6, 18), short_title, fill=(240, 245, 255), font=font_title)
    draw.text((padding + 6, 56), meta_text, fill=(155, 175, 205), font=font_meta)

    for idx, p in enumerate(image_paths):
        r = idx // cols
        c = idx % cols
        x = padding + c * (tile_w + padding)
        y = header_h + padding + r * (tile_h + padding)
        try:
            with Image.open(p) as im:
                im = im.convert("RGB")
                im.thumbnail((tile_w, tile_h), Image.Resampling.LANCZOS)
                bg = Image.new("RGB", (tile_w, tile_h), (0, 0, 0))
                ox = (tile_w - im.width) // 2
                oy = (tile_h - im.height) // 2
                bg.paste(im, (ox, oy))
                canvas.paste(bg, (x, y))
        except Exception:
            pass

    canvas.save(out_path, "JPEG", quality=90, optimize=True)
    return out_path


async def generate_sample_clip(
    video_path: str,
    start_sec: float,
    duration_sec: float,
    out_path: str,
    fast_mode: bool = True,
) -> bool:
    if fast_mode:
        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{start_sec:.2f}",
            "-i", video_path,
            "-t", f"{duration_sec:.2f}",
            "-map", "0:v:0",
            "-map", "0:a?",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            "-movflags", "+faststart",
            out_path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{start_sec:.2f}",
            "-i", video_path,
            "-t", f"{duration_sec:.2f}",
            "-map", "0:v:0",
            "-map", "0:a?",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            out_path,
        ]
    rc, _, _ = await run_cmd(cmd)
    return rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0


async def smart_merge_videos(
    video_paths: list[str],
    out_path: str,
    work_dir: str,
) -> tuple[bool, str]:
    infos = [await probe_video(p) for p in video_paths]
    first = infos[0]

    # Check if lossless concat demuxer is safe
    same_specs = all(
        inf["vcodec"] == first["vcodec"]
        and inf["width"] == first["width"]
        and inf["height"] == first["height"]
        and inf["has_audio"] == first["has_audio"]
        and (not inf["has_audio"] or inf["acodec"] == first["acodec"])
        for inf in infos
    )

    if same_specs and first["width"] > 0:
        list_file = os.path.join(work_dir, "concat.txt")
        with open(list_file, "w", encoding="utf-8") as f:
            for p in video_paths:
                escaped = p.replace("'", "'\\''")
                f.write(f"file '{escaped}'\n")
        cmd = [
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", list_file,
            "-c", "copy",
            "-movflags", "+faststart",
            out_path,
        ]
        rc, _, err = await run_cmd(cmd)
        if rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            return True, "⚡ Fast Lossless Merge (Stream Copy)"

    # Fallback: Smart Normalize + Re-encode Merge (handles different resolutions/codecs/audio)
    target_w = first["width"] if first["width"] > 0 else 1280
    target_h = first["height"] if first["height"] > 0 else 720
    target_w -= target_w % 2
    target_h -= target_h % 2
    target_fps = first["fps"] if 10 <= first["fps"] <= 60 else 30.0

    cmd = ["ffmpeg", "-y"]
    for p in video_paths:
        cmd.extend(["-i", p])

    any_audio = any(inf["has_audio"] for inf in infos)
    filter_parts = []
    concat_inputs = []

    for i, inf in enumerate(infos):
        filter_parts.append(
            f"[{i}:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
            f"fps={target_fps},format=yuv420p[v{i}]"
        )
        if any_audio:
            if inf["has_audio"]:
                filter_parts.append(
                    f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
                )
            else:
                dur = max(0.1, inf["duration"] or 1.0)
                filter_parts.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=duration={dur:.3f}[a{i}]"
                )
            concat_inputs.append(f"[v{i}][a{i}]")
        else:
            concat_inputs.append(f"[v{i}]")

    n = len(video_paths)
    if any_audio:
        filter_parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[outv][outa]")
        maps = ["-map", "[outv]", "-map", "[outa]"]
    else:
        filter_parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=0[outv]")
        maps = ["-map", "[outv]"]

    cmd.extend(["-filter_complex", ";".join(filter_parts)])
    cmd.extend(maps)
    cmd.extend([
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        out_path,
    ])
    rc, _, err = await run_cmd(cmd)
    if rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return True, "🔄 Smart Normalized Merge (Auto-Scaled)"
    return False, err[-600:] if err else "FFmpeg merge failed"
