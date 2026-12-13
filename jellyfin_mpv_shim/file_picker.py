"""A native "open file" window, for picking certificate files.

mpvtk has no file dialog of its own, so this asks the desktop for one:

* Windows: the common Open dialog (comdlg32), through ctypes;
* macOS: ``osascript`` "choose file";
* Linux and BSD: ``zenity`` or ``kdialog``, whichever is installed.

Where none of these exists (a Linux desktop without them, a Flatpak
sandbox, no display) :func:`available` is False and the caller keeps its
typed path field. :func:`pick_file` blocks until the window is closed, so
call it off the UI thread.
"""

import logging
import os
import shutil
import subprocess
import sys

log = logging.getLogger("file_picker")

#: (label, patterns) pairs, the first one is selected.
CERTIFICATE_FILTERS = (
    ("Certificates", ("*.p12", "*.pfx", "*.pem", "*.crt", "*.cer", "*.der",
                      "*.key")),
    ("All files", ("*",)),
)


def _linux_tool():
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None
    for tool in ("zenity", "kdialog"):
        if shutil.which(tool):
            return tool
    return None


def available():
    """Whether :func:`pick_file` can show a window here."""
    if sys.platform == "win32":
        return True
    if sys.platform == "darwin":
        return shutil.which("osascript") is not None
    return _linux_tool() is not None


def pick_file(title, filters=CERTIFICATE_FILTERS, initial_dir=None):
    """The path of the file chosen, or None when the window was cancelled
    or could not be shown. Never raises."""
    if initial_dir and not os.path.isdir(initial_dir):
        initial_dir = None
    try:
        if sys.platform == "win32":
            return _pick_windows(title, filters, initial_dir)
        if sys.platform == "darwin":
            return _pick_macos(title, initial_dir)
        tool = _linux_tool()
        if tool == "zenity":
            return _pick_zenity(title, filters, initial_dir)
        if tool == "kdialog":
            return _pick_kdialog(title, filters, initial_dir)
    except Exception:
        log.warning("The file window could not be shown.", exc_info=True)
    return None


def _run(cmd):
    """stdout of ``cmd`` stripped, or None for a cancel or an error."""
    proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True)
    path = (proc.stdout or "").strip()
    return path if proc.returncode == 0 and path else None


def _pick_macos(title, initial_dir):
    script = 'POSIX path of (choose file with prompt %s' % _as_string(title)
    if initial_dir:
        script += ' default location (POSIX file %s)' % _as_string(
            initial_dir)
    return _run(["osascript", "-e", script + ")"])


def _as_string(text):
    """An AppleScript string literal."""
    return '"%s"' % text.replace("\\", "\\\\").replace('"', '\\"')


def _pick_zenity(title, filters, initial_dir):
    cmd = ["zenity", "--file-selection", "--title=" + title]
    if initial_dir:
        cmd.append("--filename=" + os.path.join(initial_dir, ""))
    for label, patterns in filters:
        cmd.append("--file-filter=%s | %s" % (label, " ".join(patterns)))
    return _run(cmd)


def _pick_kdialog(title, filters, initial_dir):
    spec = "\n".join("%s|%s" % (" ".join(patterns), label)
                     for label, patterns in filters)
    return _run(["kdialog", "--title", title, "--getopenfilename",
                 initial_dir or os.path.expanduser("~"), spec])


# ------------------------------------------------------------------ Windows

def _pick_windows(title, filters, initial_dir):
    import ctypes
    from ctypes import wintypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", ctypes.c_void_p),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", ctypes.c_void_p),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", ctypes.c_void_p),
            ("lpTemplateName", wintypes.LPCWSTR),
            ("pvReserved", ctypes.c_void_p),
            ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    OFN_NOCHANGEDIR = 0x8
    OFN_HIDEREADONLY = 0x4
    OFN_PATHMUSTEXIST = 0x800
    OFN_FILEMUSTEXIST = 0x1000
    OFN_EXPLORER = 0x80000

    # "label\0*.a;*.b\0...\0\0": a buffer, a str with NULs can not be passed.
    spec = "".join("%s (%s)\0%s\0" % (
        label, ", ".join(patterns),
        ";".join("*.*" if p == "*" else p for p in patterns))
        for label, patterns in filters) + "\0"
    filter_buf = ctypes.create_unicode_buffer(spec, len(spec))
    file_buf = ctypes.create_unicode_buffer(4096)

    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    # No owner window. Owning it by mpv's window, which belongs to another
    # thread of this process, joins the two threads' input and can freeze
    # the player while the window is open. A new window of the app the
    # user is in comes up in front anyway.
    ofn.hwndOwner = None
    ofn.lpstrFilter = ctypes.cast(filter_buf, ctypes.c_void_p)
    ofn.nFilterIndex = 1
    ofn.lpstrFile = ctypes.cast(file_buf, ctypes.c_void_p)
    ofn.nMaxFile = len(file_buf)
    ofn.lpstrInitialDir = initial_dir
    ofn.lpstrTitle = title
    ofn.Flags = (OFN_EXPLORER | OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST
                 | OFN_HIDEREADONLY | OFN_NOCHANGEDIR)

    ole32 = ctypes.windll.ole32
    # The Explorer-style dialog needs COM on this (worker) thread.
    hr = ole32.CoInitializeEx(None, 0x2)        # COINIT_APARTMENTTHREADED
    try:
        if ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
            return file_buf.value or None
        err = ctypes.windll.comdlg32.CommDlgExtendedError()
        if err:
            log.warning("The file window failed (error 0x%x).", err)
        return None
    finally:
        if hr in (0, 1):                        # S_OK, S_FALSE
            ole32.CoUninitialize()
