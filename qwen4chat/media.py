"""图片输入：路径/剪贴板读取、格式转换、image_url 编码。"""
import base64
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import unicodedata
import urllib.error
import urllib.request
import zlib


IMAGE_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


MAX_IMAGE_BYTES = 20 * 1024 * 1024   # 单张图片上限 20MB（base64 后约 27MB）


IMAGE_PART_TYPES = ("image_url", "input_image", "image")


IMAGE_TOKEN_EST = 2048               # 图片 token 无法在客户端精确计数，按每张保守估算


def is_image_path(path):
    return os.path.splitext(path or "")[1].lower() in IMAGE_EXT_MIME


def _load_image_part(path):
    """读取图片并转成 OpenAI 兼容的 image_url data URI part；失败返回 (None, 原因)。"""
    p = os.path.expanduser(path)
    ext = os.path.splitext(p)[1].lower()
    mime = IMAGE_EXT_MIME.get(ext)
    if not mime:
        return None, f"不支持的图片格式：{path}（支持 png/jpg/jpeg/webp/gif/bmp）"
    if not os.path.isfile(p):
        return None, f"文件不存在：{path}"
    try:
        size = os.path.getsize(p)
        if size > MAX_IMAGE_BYTES:
            return None, f"图片过大：{path}（{size / 1048576:.1f}MB，上限 {MAX_IMAGE_BYTES // 1048576}MB）"
        with open(p, "rb") as f:
            raw = f.read()
    except Exception as e:
        return None, f"读取失败：{path}：{e}"
    if not raw:
        return None, f"空文件：{path}"
    return {"type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}}, None


def _image_part_from_bytes(raw, mime="image/png"):
    return {"type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}}


def _clipboard_via_tools():
    """非 macOS 或已安装 pngpaste 时优先走命令行工具；返回 (bytes, ext) 或 None。"""
    candidates = [
        (["pngpaste", "-"], "png"),
        (["wl-paste", "--no-newline", "--type", "image/png"], "png"),
        (["xclip", "-selection", "clipboard", "-t", "image/png", "-o"], "png"),
    ]
    for cmd, ext in candidates:
        if not shutil.which(cmd[0]):
            continue
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=3)
        except Exception:
            continue
        if r.returncode == 0 and r.stdout:
            return r.stdout, ext
    return None


def _clipboard_via_osascript():
    """macOS：用 AppleScript 读取剪贴板里的 PNGf/TIFF/JPEG 数据（«data XXXX<hex>»）。"""
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return None
    for cls, ext in (("PNGf", "png"), ("TIFF", "tiff"), ("JPEG", "jpg")):
        try:
            r = subprocess.run(["osascript", "-e", f"get the clipboard as «class {cls}»"],
                               capture_output=True, text=True, timeout=3)
        except Exception:
            continue
        if r.returncode != 0:
            continue
        m = re.search(r"«data [A-Za-z0-9]{4}([0-9A-Fa-f]+)»", r.stdout or "")
        if not m:
            continue
        try:
            raw = bytes.fromhex(m.group(1))
        except ValueError:
            continue
        if raw:
            return raw, ext
    return None


def _convert_image_to_png(raw, ext):
    """把 TIFF/JPEG 转成 PNG（macOS 用 sips）；失败则原样返回。"""
    if ext == "png":
        return raw
    tmpdir = tempfile.mkdtemp(prefix="qwen4-clip-")
    try:
        src = os.path.join(tmpdir, f"clip.{ext}")
        dst = os.path.join(tmpdir, "clip.png")
        with open(src, "wb") as f:
            f.write(raw)
        sips = shutil.which("sips")
        if sips:
            subprocess.run([sips, "-s", "format", "png", src, "--out", dst],
                           capture_output=True, timeout=5)
            if os.path.isfile(dst) and os.path.getsize(dst) > 0:
                with open(dst, "rb") as f:
                    return f.read()
    except Exception:
        pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return raw


def read_clipboard_image():
    """读取剪贴板图片，返回 (png_bytes, 扩展名)；失败抛 RuntimeError。"""
    res = _clipboard_via_tools() or _clipboard_via_osascript()
    if res is None:
        raise RuntimeError("剪贴板里没有图片（支持 PNG/TIFF/JPEG），或本机缺少 pngpaste/osascript；"
                           "也可以先存成文件再用 /img <路径>")
    raw, ext = res
    raw = _convert_image_to_png(raw, ext)
    return raw, "png"


CLIP_TOKENS = ("--clip", "-c", "--paste", "@clip")


def _parse_img_args(arg):
    """解析 /img 参数：返回 (paths, question, clipboard, error)。
    无参数或首参数为 --clip/-c/--paste/@clip 时表示读取剪贴板图片。"""
    try:
        toks = shlex.split(arg or "")
    except ValueError:
        toks = (arg or "").split()
    if not toks:
        return [], "", True, None
    if toks[0] in CLIP_TOKENS:
        return [], " ".join(toks[1:]), True, None
    paths, rest = [], []
    for t in toks:
        if not rest and is_image_path(t):
            paths.append(t)
        else:
            rest.append(t)
    if not paths:
        return None, None, False, ("未识别到图片路径（支持 png/jpg/jpeg/webp/gif/bmp；"
                                   "路径含空格请加引号；读剪贴板用 /img 或 /img --clip）")
    return paths, " ".join(rest), False, None
