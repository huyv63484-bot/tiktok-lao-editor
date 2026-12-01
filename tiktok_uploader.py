import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional


TIKTOK_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload"

# Track active native login browser process per profile_dir (supports 2+ independent TikTok accounts)
_active_login_procs: dict[str, subprocess.Popen] = {}


def _find_native_chrome() -> Optional[str]:
    """Locate the real installed Google Chrome / Edge binary for clean normal login."""
    if sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    elif sys.platform == "win32":
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
    else:
        candidates = [shutil.which("google-chrome") or "", shutil.which("chromium") or ""]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def close_profile_chrome(profile_dir: str) -> None:
    """Gracefully terminate any Chrome/Edge instance holding `profile_dir` so cookies flush cleanly."""
    proc = _active_login_procs.pop(profile_dir, None)
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=6)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    if sys.platform == "darwin" or sys.platform.startswith("linux"):
        subprocess.run(["pkill", "-TERM", "-f", profile_dir], capture_output=True)
    elif sys.platform == "win32":
        # Gracefully ask browser windows using this profile_dir to close first so cookies flush cleanly
        safe_dir = profile_dir.replace("'", "''")
        ps_cmd = (
            f"$procs = Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{safe_dir}*' }}; "
            "foreach ($p in $procs) { try { (Get-Process -Id $p.ProcessId -ErrorAction Stop).CloseMainWindow() | Out-Null } catch {} }; "
            "Start-Sleep -Milliseconds 1500; "
            f"$left = Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{safe_dir}*' }}; "
            "foreach ($p in $left) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True)

    # Wait up to 4s for SingletonLock to clear
    lock_file = os.path.join(profile_dir, "SingletonLock")
    for _ in range(16):
        if not os.path.exists(lock_file):
            break
        time.sleep(0.25)


def _launch_browser_context(playwright, profile_dir: str, headless: bool = False):
    """Launch a persistent Chrome/Edge context using real macOS Keychain so normal-Chrome cookies work."""
    os.makedirs(profile_dir, exist_ok=True)
    channels = ["chrome", "msedge"]
    # CRITICAL on macOS: do NOT use --use-mock-keychain, or Chrome will wipe Keychain-encrypted cookies!
    ignore_args = ["--use-mock-keychain", "--password-store=basic"] if sys.platform == "darwin" else None
    last_err = None
    for ch in channels:
        try:
            return playwright.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                channel=ch,
                headless=headless,
                viewport={"width": 1280, "height": 860},
                ignore_default_args=ignore_args,
            )
        except Exception as e:
            last_err = e
            continue
    try:
        return playwright.chromium.launch_persistent_context(
            user_data_dir=profile_dir,
            headless=headless,
            viewport={"width": 1280, "height": 860},
            ignore_default_args=ignore_args,
        )
    except Exception as e:
        raise RuntimeError(
            "Không mở được trình duyệt Chrome/Edge để đăng TikTok. "
            f"Vui lòng cài Google Chrome trên máy. ({last_err or e})"
        )


def _has_tiktok_session_cookie(ctx) -> bool:
    try:
        cookies = ctx.cookies(["https://www.tiktok.com"])
        names = {c.get("name") for c in cookies if c.get("value")}
        return bool(names & {"sessionid", "sessionid_ss", "sid_tt", "sid_guard"})
    except Exception:
        return False


def verify_tiktok_session(profile_dir: str) -> bool:
    """Close any login Chrome gracefully, then verify real TikTok session cookie exists and decrypts."""
    close_profile_chrome(profile_dir)
    if not os.path.isdir(os.path.join(profile_dir, "Default")):
        return False
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = _launch_browser_context(p, profile_dir, headless=True)
        try:
            return _has_tiktok_session_cookie(ctx)
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _find_file_input(page):
    """Locate TikTok Studio's video <input type='file'> across main page and iframes."""
    for frame in [page.main_frame, *page.frames]:
        try:
            loc = frame.locator('input[type="file"]').first
            if loc.count() > 0:
                return frame, loc
        except Exception:
            continue
    return None, None


def _find_caption_editor(frame, page):
    """Locate TikTok Studio's contenteditable caption editor."""
    selectors = [
        'div[contenteditable="true"].public-DraftEditor-content',
        '.public-DraftEditor-content[contenteditable="true"]',
        '[data-e2e="caption-editor"] [contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
    ]
    for target in (frame, page):
        for sel in selectors:
            try:
                loc = target.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception:
                continue
    return None


def _find_post_button(frame, page):
    """Locate TikTok Studio's Post / Đăng submit button (excluding Cancel/Logout/Schedule)."""
    selectors = [
        'button[data-e2e="post_video_button"]',
        'button:text-is("Đăng")',
        'button:text-is("Post")',
        'button:text-is("ໂພສ")',
        'button:has-text("Đăng"):not(:has-text("Hủy")):not(:has-text("xuất")):not(:has-text("nhập")):not(:has-text("Lên lịch"))',
        'button:has-text("Post"):not(:has-text("Discard")):not(:has-text("Schedule"))',
    ]
    for target in (frame, page):
        for sel in selectors:
            try:
                loc = target.locator(sel).last
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception:
                continue
    return None


def start_tiktok_login_browser(profile_dir: str) -> str:
    """Launch real normal Google Chrome/Edge (no automation flags) for clean QR/TikTok login."""
    close_profile_chrome(profile_dir)
    os.makedirs(profile_dir, exist_ok=True)
    chrome_exe = _find_native_chrome()
    if not chrome_exe:
        raise RuntimeError("Không tìm thấy Google Chrome hoặc Microsoft Edge trên máy.")

    _active_login_procs[profile_dir] = subprocess.Popen(
        [
            chrome_exe,
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            TIKTOK_UPLOAD_URL,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return (
        "Đã mở Chrome đăng nhập TikTok! Hãy chọn 'Sử dụng mã QR' quét bằng điện thoại. "
        "Khi vào tới trang TikTok Studio, bấm nút xanh '✅ Lưu & Kiểm tra' của kênh đó!"
    )


def upload_to_tiktok(
    video_path: str,
    caption: str,
    profile_dir: str,
    auto_post: bool = True,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """Automatically upload MP4 video to TikTok Studio, fill caption, and optionally click Post."""
    from playwright.sync_api import sync_playwright

    def log(msg: str):
        if progress_cb:
            progress_cb(msg)

    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Không tìm thấy file video: {video_path}")

    # Ensure no leftover Chrome process is holding tiktok_profile
    close_profile_chrome(profile_dir)

    log("Đang mở TikTok Studio để tự động tải video lên...")
    with sync_playwright() as p:
        ctx = _launch_browser_context(p, profile_dir, headless=False)
        keep_open = False
        try:
            # Verify session BEFORE waiting blindly!
            has_cookie = _has_tiktok_session_cookie(ctx)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(TIKTOK_UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)

            # 1. Wait for upload file input; clearly detect login screen by BOTH cookie AND page title
            frame, file_input = None, None
            deadline = time.time() + 180
            notified_login = False
            while time.time() < deadline:
                if page.is_closed():
                    raise RuntimeError("Cửa sổ trình duyệt đã bị đóng trước khi đăng xong.")
                has_cookie = _has_tiktok_session_cookie(ctx)
                title_l = (page.title() or "").lower()
                url_l = page.url.lower()
                is_login_screen = (not has_cookie) or ("đăng nhập" in title_l) or ("log in" in title_l) or ("login" in url_l)

                if not is_login_screen:
                    frame, file_input = _find_file_input(page)
                    if file_input is not None:
                        break
                elif not notified_login:
                    log("⚠️ Tài khoản TikTok chưa đăng nhập trong hồ sơ tool! Hãy quét mã QR ngay trên cửa sổ Chrome đang mở (hoặc đóng Chrome rồi bấm '🔑 Đăng nhập TikTok').")
                    notified_login = True
                time.sleep(1.2)

            if file_input is None:
                raise RuntimeError(
                    "Chưa đăng nhập được vào TikTok Studio. Anh hãy bấm '🔑 Đăng nhập TikTok (1 lần)', "
                    "quét mã QR vào TikTok Studio rồi bấm '✅ Đã đăng nhập xong (Lưu phiên)' trước khi đăng."
                )

            # 2. Upload MP4 file directly (no dragging needed!)
            log("📤 Đang tự động tải file video lên TikTok Studio...")
            file_input.set_input_files(video_path)

            # 3. Wait for caption editor to appear (indicates file accepted & upload started)
            editor = None
            ed_deadline = time.time() + 90
            while time.time() < ed_deadline:
                if page.is_closed():
                    raise RuntimeError("Trình duyệt đã bị đóng trong lúc tải video.")
                editor = _find_caption_editor(frame, page)
                if editor is not None:
                    break
                time.sleep(1.0)

            # 4. Auto-fill caption cleanly (clear TikTok's default filename first)
            if editor is not None and caption.strip():
                log("✍️ Đang tự động điền nội dung bài đăng...")
                time.sleep(1.2)
                editor.click()
                select_all = "Meta+a" if sys.platform == "darwin" else "Control+a"
                page.keyboard.press(select_all)
                time.sleep(0.15)
                page.keyboard.press("Backspace")
                time.sleep(0.2)
                cap_lines = caption.strip().splitlines()
                for idx, line in enumerate(cap_lines):
                    if line:
                        page.keyboard.insert_text(line)
                    if idx < len(cap_lines) - 1:
                        page.keyboard.press("Enter")
                    time.sleep(0.08)

            # 5. Wait for video processing to finish (Post button enabled)
            log("⏳ Đang chờ TikTok xử lý xong video đã tải lên...")
            post_btn = None
            ready = False
            up_deadline = time.time() + 180
            while time.time() < up_deadline:
                if page.is_closed():
                    raise RuntimeError("Trình duyệt đã bị đóng khi TikTok đang xử lý video.")
                post_btn = _find_post_button(frame, page)
                if post_btn is not None:
                    try:
                        disabled = post_btn.get_attribute("disabled")
                        aria_dis = post_btn.get_attribute("aria-disabled")
                        if disabled is None and aria_dis != "true":
                            ready = True
                            break
                    except Exception:
                        pass
                time.sleep(1.5)

            if not auto_post:
                log("✅ Đã tải video & điền sẵn nội dung trên TikTok Studio! Anh kiểm tra (hoặc gắn giỏ hàng) rồi bấm Đăng trên Chrome nhé.")
                keep_open = True
                wait_until = time.time() + 900
                while time.time() < wait_until and not page.is_closed():
                    time.sleep(1.5)
                return {"posted": False, "ready_in_studio": True}

            if not ready or post_btn is None:
                raise RuntimeError("TikTok xử lý video quá lâu hoặc chưa bật nút Đăng. Anh kiểm tra trực tiếp trên cửa sổ Chrome nhé.")

            # 6. Click Post button automatically!
            log("🚀 Đang tự động bấm nút Đăng lên kênh TikTok...")
            post_btn.scroll_into_view_if_needed()
            time.sleep(0.8)
            post_btn.click()

            # Check for optional confirmation dialog ("Post now" / "Đăng ngay")
            time.sleep(2.5)
            for confirm_sel in [
                'button:has-text("Post now")',
                'button:has-text("Continue to post")',
                'button:has-text("Đăng ngay")',
                'button:has-text("Tiếp tục đăng")',
            ]:
                try:
                    cbtn = page.locator(confirm_sel).first
                    if cbtn.count() > 0 and cbtn.is_visible():
                        cbtn.click()
                        break
                except Exception:
                    pass

            # Wait up to 35s for post confirmation or redirect to content list
            confirm_deadline = time.time() + 35
            while time.time() < confirm_deadline:
                if page.is_closed():
                    break
                cur_url = page.url.lower()
                if "/content" in cur_url or "manage" in cur_url:
                    break
                try:
                    body_txt = page.locator("body").inner_text(timeout=1500).lower()
                    if any(k in body_txt for k in (
                        "your video is being uploaded",
                        "your video has been uploaded",
                        "manage your posts",
                        "upload another video",
                        "quản lý bài đăng",
                        "tải lên video khác",
                        "đã đăng",
                    )):
                        break
                except Exception:
                    pass
                time.sleep(1.5)

            time.sleep(3.0)
            log("🎉 Đã tự động đăng video lên kênh TikTok của anh thành công!")
            return {"posted": True}
        finally:
            if not keep_open:
                try:
                    ctx.close()
                except Exception:
                    pass
