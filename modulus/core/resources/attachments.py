# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Images a person attaches to a request: reading an image file or the clipboard, shrinking one that is too
big, and carrying the images from the place a request is typed to the agent that answers it.

The images travel in a context variable (`with_images`), because a request goes through the deployment
and the flow engine as plain text. The first agent to `take()` them puts them on its user message.
"""
import contextlib
import contextvars
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import unquote, urlparse

from modulus.core.resources.llm.messages import Image

MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}
# The smallest of the providers' limits (Anthropic takes 5 MB per image)
MAX_IMAGE_BYTES = 5 * 1024 * 1024
# Longest sides sips shrinks an image to, in turn, until it fits
SHRINK_STEPS = (2000, 1500, 1000, 700, 400)


class ImageError(Exception):
    """An image that can't be attached: the message says why, in a sentence for the person."""


class Attachments:
    """The images of one request, given to the first agent that asks."""

    def __init__(self, images: list[Image]):
        self.images = list(images)
        self._taken = False
        self._lock = threading.Lock()

    def take(self) -> list[Image]:
        with self._lock:
            if self._taken:
                return []
            self._taken = True
            return list(self.images)


_current: contextvars.ContextVar[Attachments | None] = contextvars.ContextVar("attachments", default=None)


@contextlib.contextmanager
def with_images(images: list[Image]):
    token = _current.set(Attachments(images) if images else None)
    try:
        yield
    finally:
        _current.reset(token)


def take_images() -> list[Image]:
    """The images of the current request, once: the agent that gets them sends them with its request."""
    current = _current.get()
    return current.take() if current else []


def current_images() -> list[Image]:
    """The images of the current request, for saving the exchange."""
    current = _current.get()
    return list(current.images) if current else []


def is_image_name(name: str) -> bool:
    return Path(name).suffix.lower() in MEDIA_TYPES


def image_path(text: str, base: Path | None = None) -> Path | None:
    """
    The image file a pasted or dragged text names, or None. Terminals paste a dragged file as a bare,
    quoted, backslash-escaped or file:// path.
    """
    text = text.strip()
    if not text or "\n" in text:
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    elif text.startswith("file://"):
        text = unquote(urlparse(text).path)
    else:
        text = re.sub(r"\\(.)", r"\1", text)
    if not is_image_name(text):
        return None
    path = Path(text).expanduser()
    if not path.is_absolute() and base is not None:
        path = base / path
    return path if path.is_file() else None


def _sips(source: Path, size: int, target: Path) -> bool:
    try:
        done = subprocess.run(["sips", "-Z", str(size), str(source), "--out", str(target)],
                              capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and target.is_file()


def fit(data: bytes, media_type: str, name: str, limit: int = MAX_IMAGE_BYTES) -> bytes:
    """The image's bytes, shrunk with sips (macOS) when over `limit`; an ImageError when that isn't possible."""
    if len(data) <= limit:
        return data
    mb = f"{len(data) / 1048576:.1f} MB"
    if sys.platform != "darwin" or not shutil.which("sips"):
        raise ImageError(f"{name} is {mb}, over the {limit // 1048576} MB limit for images, and sips (macOS) "
                         f"isn't available to shrink it: resize it and attach it again")
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / ("in" + (Path(name).suffix or ".png"))
        source.write_bytes(data)
        for size in SHRINK_STEPS:
            target = Path(folder) / f"out{size}{source.suffix}"
            if _sips(source, size, target) and target.stat().st_size <= limit:
                return target.read_bytes()
    raise ImageError(f"{name} is {mb}, over the {limit // 1048576} MB limit for images, and sips couldn't shrink it enough")


def make_image(data: bytes, media_type: str, name: str) -> Image:
    return Image(media_type, fit(data, media_type, name), name)


def load_image(path: str | Path) -> Image:
    """An image from a file, or an ImageError saying why it can't be attached."""
    path = Path(path).expanduser()
    media_type = MEDIA_TYPES.get(path.suffix.lower())
    if media_type is None:
        raise ImageError(f"{path.name} isn't an image Modulus can attach (png, jpg, jpeg, gif or webp)")
    try:
        data = path.read_bytes()
    except OSError as e:
        raise ImageError(f"can't read {path}: {e.strerror or e}") from e
    if not data:
        raise ImageError(f"{path.name} is empty")
    return make_image(data, media_type, path.name)


def _run(command: list[str]) -> bytes | None:
    """A command's output, None when it's missing or fails. Replaced in tests by a fake clipboard."""
    try:
        done = subprocess.run(command, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


_MAC_SCRIPT = """\
set png to (the clipboard as «class PNGf»)
set f to open for access POSIX file "{path}" with write permission
set eof f to 0
write png to f
close access f
"""

NO_CLIPBOARD_IMAGE = "there's no image on the clipboard"


def clipboard_image() -> Image:
    """The image on the clipboard (macOS: osascript; Linux: wl-paste or xclip), or an ImageError saying why not."""
    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "clipboard.png"
            if _run(["osascript", "-e", _MAC_SCRIPT.format(path=target)]) is None or not target.is_file():
                raise ImageError(NO_CLIPBOARD_IMAGE)
            data = target.read_bytes()
    else:
        data = None
        found = False
        for tool, listing, read in (
            ("wl-paste", ["wl-paste", "--list-types"], lambda t: ["wl-paste", "--type", t]),
            ("xclip", ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
             lambda t: ["xclip", "-selection", "clipboard", "-t", t, "-o"]),
        ):
            if shutil.which(tool) is None:
                continue
            found = True
            types = (_run(listing) or b"").decode("utf-8", "replace").split()
            wanted = next((t for t in ("image/png", "image/jpeg", "image/webp", "image/gif") if t in types), None)
            if wanted:
                data = _run(read(wanted))
                if data:
                    break
        if not found:
            raise ImageError("can't read the clipboard: install wl-clipboard (Wayland) or xclip (X11)")
        if not data:
            raise ImageError(NO_CLIPBOARD_IMAGE)
    if not data:
        raise ImageError(NO_CLIPBOARD_IMAGE)
    return make_image(data, sniff(data), "clipboard.png")


def sniff(data: bytes) -> str:
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


_PLACEHOLDER_RE = re.compile(r"\[image #(\d+)(?:: [^\]]*)?\]")
# @path words of a request; a path with spaces can't be written this way
_AT_RE = re.compile(r"(?<![\w@])@(\"[^\"\n]+\"|'[^'\n]+'|\S+)")


class ImageStore:
    """
    The images attached to the drafts of one chat. A draft shows each as `[image #N: name]`; the images
    sent with a request are those whose placeholder is still in its text, so deleting one drops the image.
    """

    def __init__(self):
        self._images: dict[int, Image] = {}
        self._next = 1
        self._pending: list[int] = []
        self._lock = threading.Lock()

    def add(self, image: Image) -> str:
        with self._lock:
            number = self._next
            self._next += 1
            self._images[number] = image
            return f"[image #{number}: {image.name or 'image'}]"

    def paste(self, text: str, base: Path | None = None) -> str | None:
        """The placeholder for a pasted or dragged image path, None when the text isn't one."""
        path = image_path(text, base)
        if path is None:
            return None
        return self.add(load_image(path))

    def hold(self, image: Image) -> str:
        """Attach to the next request even if the person doesn't write the placeholder (/paste-image)."""
        placeholder = self.add(image)
        with self._lock:
            self._pending.append(self._next - 1)
        return placeholder

    def resolve(self, text: str, base: Path | None = None) -> tuple[str, list[Image], list[str]]:
        """
        A request ready to send: `@image.png` words replaced by placeholders, and the images whose
        placeholders it contains, in order. Also returns what went wrong with any that couldn't be attached.
        """
        problems: list[str] = []

        def at(match: re.Match) -> str:
            word = match.group(1).strip("\"'")
            path = Path(word).expanduser()
            if not is_image_name(word):
                return match.group(0)
            if not path.is_absolute() and base is not None:
                path = base / path
            if not path.is_file():
                return match.group(0)
            try:
                return self.add(load_image(path))
            except ImageError as e:
                problems.append(str(e))
                return match.group(0)

        text = _AT_RE.sub(at, text)
        with self._lock:
            pending, self._pending = self._pending, []
        for number in pending:
            if f"[image #{number}" not in text and number in self._images:
                text = f"[image #{number}: {self._images[number].name or 'image'}] {text}".rstrip()
        images, seen = [], set()
        for match in _PLACEHOLDER_RE.finditer(text):
            number = int(match.group(1))
            if number in self._images and number not in seen:
                seen.add(number)
                images.append(self._images[number])
        return text, images, problems


def option_images(paths: list[str]) -> list[Image]:
    """Images for `--image PATH`, an ImageError for the first that can't be read."""
    return [load_image(os.path.expanduser(p)) for p in paths]
