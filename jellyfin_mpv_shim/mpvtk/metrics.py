"""Measured font metrics shared by Python layout and the Lua renderer.

Advances and pair kerning are measured with Pillow against a real font
file, applied to layout (layout.set_metrics) and pushed to the renderer
(mpvtk-metrics) with the family name for libass's ``\\fn``, so both sides
agree on text widths. The heuristic tables in layout.py/renderer.lua are
the fallback for what is not measured. See `mpvtk/GUIDE.md` section 6.3.
"""

import json
import logging
import os
import sys
import tempfile

log = logging.getLogger("mpvtk")

# Bump when the measurement logic changes (invalidates disk caches).
_METRICS_VERSION = 2

# Candidates per platform; Pillow searches the system font paths.
_CANDIDATES = [
    "DejaVuSans.ttf",  # Linux (and the demo's poster font)
    "segoeui.ttf",  # Windows
    "arial.ttf",
    "Helvetica.ttc",  # macOS
]

_MEASURE_SIZE = 128

#: DejaVu Sans' ascender+descender box at ``_MEASURE_SIZE``, and the size
#: the whole app is drawn at.
#:
#: libass reads ``\fs`` as that box rather than as the em (VSFilter compat),
#: and the box is font-relative -- 150 for DejaVu Sans, 172 for Segoe UI,
#: both measured. Feeding the nominal size straight in therefore drew a
#: 14.5px em on Linux and a 12.7px em on Windows for the same 17, with every
#: box around it identical, because the width table carried the same
#: per-face factor and predicted the smaller text correctly.
#:
#: **Linux is the reference**, so every face is stretched to the size this
#: box would have drawn (:func:`_fs_multiplier`, applied by the renderer)
#: and the width table is a fraction of the nominal size on every platform.
#: Conforming to the nominal number instead would have been the same fix
#: with every string on every platform 17% larger.
_REFERENCE_HEIGHT = 150.0

#: Nominal size -> the em libass ends up drawing. A constant, because the
#: renderer now cancels the face out; folding a face into this as well would
#: apply the correction twice.
_WIDTH_FACTOR = _MEASURE_SIZE / _REFERENCE_HEIGHT


def _load_font():
    # See pilfont._load -- same reason, and this one matters twice over:
    # what is measured here becomes layout.text_width's model of libass.
    from ..win_fribidi import preload

    preload()
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    for name in _CANDIDATES:
        try:
            return ImageFont.truetype(name, _MEASURE_SIZE)
        except OSError:
            continue
    return None


def _fs_multiplier(font):
    """What to multiply a nominal size by before it reaches ``\\fs``.

    1.0 for a face with the reference box, more for a taller one. The only
    place a face's own metrics are read -- see ``_REFERENCE_HEIGHT``.
    """
    try:
        ascent, descent = font.getmetrics()
    except AttributeError:  # Pillow too old to measure anything
        return 1.0
    box = float(ascent + descent)
    return box / _REFERENCE_HEIGHT if box > 0 else 1.0


def measure_kerning():
    """Pair-kerning adjustments as {2-char string: em fraction}, only
    non-zero pairs, with the libass fs factor folded in. ~9k getlength
    calls — call from a background thread and hot-swap the table in
    (layout.set_metrics + a second mpvtk-metrics push)."""
    font = _load_font()
    if font is None:
        return None
    try:
        chars = [chr(i) for i in range(32, 127)]
        single = {c: font.getlength(c) for c in chars}
        kern = {}
        for a in chars:
            la = single[a]
            for b in chars:
                d = font.getlength(a + b) - la - single[b]
                if abs(d) > 0.6:  # font units of noise at 128px
                    kern[a + b] = round(d / _MEASURE_SIZE * _WIDTH_FACTOR, 4)
        log.info("mpvtk metrics: %d kerning pairs", len(kern))
        return kern
    except AttributeError:
        return None


# session state for on-demand measurement (extend_metrics)
_session_font = None
_seen_pairs = set()


def _dyn_font():
    global _session_font
    if _session_font is None:
        _session_font = _load_font()
    return _session_font


def extend_metrics(m, texts):
    """Measure codepoints/pairs from ``texts`` that aren't in ``m`` yet
    (mutates m['widths']/m['kern']); returns True if anything was added.
    The unicode pair space can't be pre-enumerated, so this measures what
    real UI text actually uses. Limited to codepoints below U+2E80, which
    is what the base font covers; CJK keeps the ~1em heuristic because
    libass draws it with a fallback font Pillow is not measuring."""
    font = _dyn_font()
    if font is None or not m:
        return False
    widths = m["widths"]
    kern = m.setdefault("kern", {})
    added = False
    for s in texts:
        prev = None
        for c in s:
            o = ord(c)
            if o < 0x20 or o >= 0x2E80:
                prev = None
                continue
            if c not in widths:
                widths[c] = round(font.getlength(c) / _MEASURE_SIZE * _WIDTH_FACTOR, 4)
                added = True
            if prev is not None and (ord(prev) > 0x7E or o > 0x7E):
                p = prev + c
                if p not in _seen_pairs:
                    _seen_pairs.add(p)
                    d = font.getlength(p) - font.getlength(prev) - font.getlength(c)
                    if abs(d) > 0.6:
                        kern[p] = round(d / _MEASURE_SIZE * _WIDTH_FACTOR, 4)
                        added = True
            prev = c
    return added


def _cache_path():
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "mpvtk-metrics.json")


def _cache_key(font):
    path = getattr(font, "path", None) or "?"
    try:
        mtime = int(os.stat(path).st_mtime)
    except OSError:
        mtime = 0
    try:
        from PIL import __version__ as pilver
    except ImportError:
        pilver = "?"
    # The layout engine is part of the key because it changes the numbers
    # and nothing else here moves when it does: Raqm applies the font's GPOS
    # kerning and Basic does not (measured, DejaVuSans at 20px: "AVATAR" is
    # 81.94px unkerned against 75.20px kerned), and Pillow picks between them
    # on whether FriBiDi loaded -- a property of the MACHINE. Without it, a
    # Windows user updating into a build that ships FriBiDi (#689) keeps the
    # old unkerned numbers forever off a same-font, same-mtime cache hit.
    engine = _layout_engine()
    return "%s|%s|%s|%s|%s" % (path, mtime, pilver, engine, _METRICS_VERSION)


def _layout_engine():
    """``"raqm"`` / ``"basic"`` / ``"?"`` -- which one Pillow will use.

    Asked of Pillow rather than of ``win_fribidi.preload``'s result: a system
    FriBiDi on the search path counts, and so does a distro Pillow built
    against raqm outright.
    """
    try:
        from PIL import features

        return "raqm" if features.check("raqm") else "basic"
    except Exception:
        return "?"


def measure_font():
    """Returns {"font": family_name, "widths": {char: fraction}, ...} or
    None when no measurable font / recent-enough Pillow is available.

    ~40ms on a fast machine and up to ~1s on weak hardware, so it is disk
    cached (see ``_cache_key``) and warm launches read ~6KB of JSON."""
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    font = _load_font()
    if font is not None:
        key = _cache_key(font)
        try:
            with open(_cache_path(), "r", encoding="utf-8") as f:
                obj = json.load(f)
            if obj.get("key") == key:
                log.info("mpvtk metrics: disk cache hit")
                return obj["data"]
        except (OSError, ValueError, KeyError):
            pass
        try:
            # printable ASCII + Latin-1 supplement (é, ü, ñ, …); other
            # scripts use the fallback widths (fullwidth heuristic for
            # CJK)
            chars = [chr(i) for i in range(32, 127)]
            chars += [chr(i) for i in range(0xA1, 0x100)]
            widths = {
                c: round(font.getlength(c) / _MEASURE_SIZE * _WIDTH_FACTOR, 4)
                for c in chars
            }
            mask_w = font.getlength("•") / _MEASURE_SIZE * _WIDTH_FACTOR
            stretch = _fs_multiplier(font)
            if not 0.1 < mask_w < 1.5:  # glyph missing/degenerate
                mask_w = 0.55
            family = font.getname()[0]
        except AttributeError:  # Pillow < 8: no getlength
            return None
        log.info(
            "mpvtk metrics: measured %s (\\fs stretch %.3f)",
            family,
            stretch,
        )
        data = {
            "font": family,
            # The renderer multiplies every \fs by this, which is what makes
            # a nominal size mean one physical size on every platform.
            "fs": round(stretch, 6),
            "widths": widths,
            "mask_w": round(mask_w, 4),
            "kern": measure_kerning() or {},
        }
        # Not durable.replace_file: a cache need not pay for its fsyncs.
        tmp = _cache_path() + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"key": key, "data": data}, f)
            os.replace(tmp, _cache_path())
        except OSError:
            log.debug("mpvtk metrics: cache not written", exc_info=True)
            try:
                os.remove(tmp)
            except OSError:
                pass
        return data
    return None
