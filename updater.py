"""Tự cập nhật TikTok Lao Editor từ GitHub (không cần cài git).

- Kiểm tra: đọc version.json trên GitHub, so với version.json trong máy.
- Cập nhật: tải gói .zip của nhánh main, chép đè file code, KHÔNG đụng tới
  config.json (Gemini key), tiktok_profile* (đăng nhập TikTok), .venv, temp, backups...
- Trước khi chép đè: sao lưu file cũ vào thư mục backups/ (giữ 3 bản gần nhất).
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
VERSION_FILE = BASE_DIR / "version.json"
BACKUP_DIR = BASE_DIR / "backups"
BACKUP_KEEP = 3
USER_AGENT = "TikTokLaoEditor-Updater/2.0"

# Không bao giờ ghi đè / xoá những thứ này khi cập nhật (key, đăng nhập, thư viện, video tạm)
PROTECTED_NAMES = {
    "config.json",
    "tiktok_profile",
    "tiktok_profile_2",
    ".venv",
    "temp",
    "output",
    "backups",
    ".git",
    "__pycache__",
}
LAUNCHER_FILES = {"CHAY_TOOL_WINDOWS.bat", "CHAY_TOOL.command"}
REQUIRED_FILES = {"app.py", "version.json"}


def load_version_info() -> dict:
    if VERSION_FILE.exists():
        try:
            return json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": "0.0.0", "github_repo": "", "branch": "main"}


def save_version_info(data: dict) -> None:
    cur = load_version_info()
    cur.update(data)
    VERSION_FILE.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def normalize_repo(repo_str: str) -> str:
    """'https://github.com/user/repo.git' hoặc 'user/repo' -> 'user/repo'."""
    s = (repo_str or "").strip().rstrip("/")
    if s.endswith(".git"):
        s = s[:-4]
    if "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    parts = [p for p in s.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return ""


def version_tuple(v) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", str(v or ""))]
    return tuple(nums) if nums else (0,)


def _http_get(url: str, timeout: int, accept: str = "") -> bytes:
    headers = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache"}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _fetch_remote_version(repo: str, branch: str) -> dict:
    """Đọc version.json mới nhất trên GitHub (API trước, raw sau)."""
    errors = []
    sources = [
        (f"https://api.github.com/repos/{repo}/contents/version.json?ref={branch}", "application/vnd.github.raw+json"),
        (f"https://raw.githubusercontent.com/{repo}/{branch}/version.json?t={int(time.time())}", ""),
    ]
    for url, accept in sources:
        try:
            data = json.loads(_http_get(url, 12, accept).decode("utf-8-sig"))
            if isinstance(data, dict) and data.get("version"):
                return data
            errors.append("version.json không hợp lệ")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                errors.append("không thấy repo (repo bị xoá, đổi tên hoặc đang để Private)")
            elif e.code == 403:
                errors.append("GitHub tạm chặn vì kiểm tra quá nhiều lần, thử lại sau ít phút")
            else:
                errors.append(f"HTTP {e.code}")
        except Exception as e:
            errors.append(str(e))
    raise RuntimeError("Không đọc được bản mới trên GitHub: " + "; ".join(dict.fromkeys(errors)))


def check_github_update() -> dict:
    vinfo = load_version_info()
    repo = normalize_repo(vinfo.get("github_repo", ""))
    branch = (vinfo.get("branch") or "main").strip() or "main"
    local_version = str(vinfo.get("version") or "0.0.0")

    if not repo:
        return {
            "configured": False,
            "has_update": False,
            "local_version": local_version,
            "message": "Bản tool này chưa gắn link GitHub nên không tự cập nhật được.",
        }

    remote = _fetch_remote_version(repo, branch)
    remote_version = str(remote.get("version") or "0.0.0")
    return {
        "configured": True,
        "repo": repo,
        "branch": branch,
        "local_version": local_version,
        "remote_version": remote_version,
        "notes": str(remote.get("notes") or ""),
        "released_at": str(remote.get("released_at") or ""),
        "has_update": version_tuple(remote_version) > version_tuple(local_version),
    }


def _is_protected(rel: str) -> bool:
    parts = rel.split("/")
    if parts[0] in PROTECTED_NAMES:
        return True
    name = parts[-1]
    return name.endswith(".env") or name == ".DS_Store" or name.endswith(".pyc")


def _make_backup(rel_paths: list[str], old_version: str) -> str:
    """Sao lưu những file sắp bị ghi đè vào backups/<bản cũ>_<giờ>/ rồi chỉ giữ 3 bản mới nhất."""
    if not rel_paths:
        return ""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest_root = BACKUP_DIR / f"v{old_version}_{stamp}"
    for rel in rel_paths:
        src = BASE_DIR / rel
        if src.is_file():
            dst = dest_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    try:
        olds = sorted((p for p in BACKUP_DIR.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in olds[BACKUP_KEEP:]:
            shutil.rmtree(p, ignore_errors=True)
    except Exception:
        pass
    return str(dest_root)


def apply_github_update() -> dict:
    """Tải bản mới nhất từ GitHub và chép đè file code (giữ nguyên key, đăng nhập TikTok, thư viện)."""
    info = check_github_update()
    if not info.get("configured"):
        raise ValueError(info.get("message") or "Chưa gắn link GitHub cho tool.")
    if not info.get("has_update"):
        return {"ok": True, "already_latest": True, "to_version": info.get("local_version"), "updated_count": 0}

    repo, branch = info["repo"], info["branch"]
    zip_bytes = _http_get(f"https://github.com/{repo}/archive/refs/heads/{branch}.zip", 90)

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        members = [m for m in zf.infolist() if not m.is_dir()]
        if not members:
            raise RuntimeError("Gói cập nhật từ GitHub bị rỗng.")
        root_prefix = members[0].filename.split("/")[0] + "/"
        incoming: dict[str, bytes] = {}
        for m in members:
            if not m.filename.startswith(root_prefix):
                continue
            rel = m.filename[len(root_prefix):]
            if not rel or _is_protected(rel):
                continue
            dest = (BASE_DIR / rel).resolve()
            if BASE_DIR not in dest.parents:  # chặn file có đường dẫn lạ ra ngoài thư mục tool
                continue
            incoming[rel] = zf.read(m)

    missing = REQUIRED_FILES - set(incoming)
    if missing:
        raise RuntimeError(f"Gói cập nhật thiếu file {', '.join(sorted(missing))} — chưa cập nhật gì cả.")

    # Chỉ ghi những file thật sự thay đổi
    changed = [rel for rel, data in incoming.items()
               if not (BASE_DIR / rel).is_file() or (BASE_DIR / rel).read_bytes() != data]
    old_req = (BASE_DIR / "requirements.txt").read_bytes() if (BASE_DIR / "requirements.txt").exists() else b""
    backup_path = _make_backup(changed, info["local_version"])

    for rel in changed:
        dest = BASE_DIR / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp_update")
        tmp.write_bytes(incoming[rel])
        os.replace(tmp, dest)

    mac_cmd = BASE_DIR / "CHAY_TOOL.command"
    if sys.platform != "win32" and mac_cmd.exists():
        try:
            os.chmod(mac_cmd, 0o755)
        except Exception:
            pass

    # Giữ link GitHub kể cả khi version.json mới quên ghi
    vnow = load_version_info()
    if not normalize_repo(vnow.get("github_repo", "")):
        save_version_info({"github_repo": repo, "branch": branch})

    pip_installed, pip_ok, pip_log = False, True, ""
    new_req = (BASE_DIR / "requirements.txt").read_bytes() if (BASE_DIR / "requirements.txt").exists() else b""
    if new_req.strip() != old_req.strip():
        pip_installed = True
        try:
            res = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt")],
                capture_output=True, encoding="utf-8", errors="replace", timeout=600, check=False,
            )
            pip_ok = res.returncode == 0
            pip_log = (res.stdout + res.stderr)[-600:]
        except Exception as e:
            pip_ok, pip_log = False, str(e)

    return {
        "ok": True,
        "already_latest": False,
        "repo": repo,
        "from_version": info["local_version"],
        "to_version": load_version_info().get("version", info["remote_version"]),
        "notes": info.get("notes", ""),
        "updated_count": len(changed),
        "updated_files": sorted(changed)[:40],
        "launcher_changed": bool(LAUNCHER_FILES & set(changed)),
        "backup_path": backup_path,
        "pip_installed": pip_installed,
        "pip_ok": pip_ok,
        "pip_log": pip_log if not pip_ok else "",
    }
