from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_from_directory

from processor import run_dual_pipeline, run_full_pipeline
from tiktok_uploader import (
    close_profile_chrome,
    start_tiktok_login_browser,
    upload_to_tiktok,
    verify_tiktok_session,
)
from updater import apply_github_update, check_github_update, load_version_info

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
TEMP_DIR = BASE_DIR / "temp"
TIKTOK_PROFILES = {
    1: BASE_DIR / "tiktok_profile",    # Keeps existing Channel 1 login intact!
    2: BASE_DIR / "tiktok_profile_2",  # Independent Channel 2 profile!
}
DEFAULT_OUTPUT_DIR = str(Path.home() / "Downloads" / "TikTok_Lao_Edited")

app = Flask(__name__)

# In-memory job tracker & per-account browser locks (allows parallel upload to Account 1 & Account 2!)
jobs: dict[str, dict] = {}
profile_locks = {1: threading.Lock(), 2: threading.Lock()}


def _get_slot(val) -> int:
    try:
        s = int(val)
        return 2 if s == 2 else 1
    except Exception:
        return 1


def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "gemini_api_key": "",
        "output_dir": DEFAULT_OUTPUT_DIR,
    }


def save_config(data: dict) -> None:
    cfg = load_config()
    cfg.update(data)
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


@app.route("/")
def index():
    cfg = load_config()
    vinfo = load_version_info()
    has_tk_1 = bool(cfg.get("tiktok_logged_in", False))
    has_tk_2 = bool(cfg.get("tiktok_logged_in_2", False))
    return render_template(
        "index.html",
        config=cfg,
        version_info=vinfo,
        has_tk_1=has_tk_1,
        has_tk_2=has_tk_2,
    )


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "GET":
        return jsonify(load_config())
    data = request.get_json(force=True) or {}
    save_config(
        {
            "gemini_api_key": data.get("gemini_api_key", "").strip(),
            "output_dir": data.get("output_dir", DEFAULT_OUTPUT_DIR).strip() or DEFAULT_OUTPUT_DIR,
        }
    )
    return jsonify({"ok": True})


@app.route("/api/process", methods=["POST"])
def api_process():
    data = request.get_json(force=True) or {}
    tiktok_url = (data.get("tiktok_url") or "").strip()
    api_key = (data.get("gemini_api_key") or "").strip()
    output_dir = (data.get("output_dir") or DEFAULT_OUTPUT_DIR).strip() or DEFAULT_OUTPUT_DIR
    speed = float(data.get("speed", 1.06))
    brightness = float(data.get("brightness", 0.05))
    add_transitions = bool(data.get("add_transitions", True))
    add_punch_zoom = bool(data.get("add_punch_zoom", True))
    enhance_audio = bool(data.get("enhance_audio", True))
    add_sfx = bool(data.get("add_sfx", True))
    text_position = data.get("text_position", "bottom_low")
    text_style = data.get("text_style", "gold")
    text_anim = data.get("text_anim", "pop")
    caption_lang = data.get("caption_lang", "lao")
    custom_lao_text = (data.get("custom_lao_text") or "").strip()
    dual_mode = bool(data.get("dual_mode", False))
    auto_upload_after = bool(data.get("auto_upload_after", False))
    auto_upload_source = data.get("auto_upload_source", "post_caption")

    if not tiktok_url:
        return jsonify({"error": "Vui lòng dán link video TikTok."}), 400

    # Persist API key & output_dir automatically for convenience
    save_config({"gemini_api_key": api_key, "output_dir": output_dir})

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {
        "status": "running",
        "message": "Đang khởi tạo...",
        "logs": ["Đang khởi tạo..."],
        "result": None,
        "error": None,
    }

    def worker():
        def cb(msg: str):
            jobs[job_id]["message"] = msg
            jobs[job_id]["logs"].append(msg)

        try:
            common_kwargs = dict(
                tiktok_url=tiktok_url,
                api_key=api_key,
                output_dir=os.path.expanduser(output_dir),
                temp_dir=str(TEMP_DIR),
                speed=speed,
                brightness=brightness,
                add_transitions=add_transitions,
                add_punch_zoom=add_punch_zoom,
                enhance_audio=enhance_audio,
                add_sfx=add_sfx,
                text_position=text_position,
                text_style=text_style,
                text_anim=text_anim,
                caption_lang=caption_lang,
                custom_lao_text=custom_lao_text,
                progress_cb=cb,
            )
            if dual_mode:
                res = run_dual_pipeline(**common_kwargs)
            else:
                res = run_full_pipeline(**common_kwargs)

            if auto_upload_after:
                if dual_mode and res.get("variant2"):
                    cb("🚀 Đang tự động đăng SONG SONG Video 1 → Kênh 1 & Video 2 → Kênh 2...")
                    cap1 = res.get("ad_post") if auto_upload_source == "ad_post" else res.get("post_caption")
                    v2 = res["variant2"]
                    cap2 = v2.get("ad_post") if auto_upload_source == "ad_post" else v2.get("post_caption")

                    def _up_slot(slot: int, vpath: str, cap: str):
                        with profile_locks[slot]:
                            return upload_to_tiktok(
                                video_path=vpath,
                                caption=cap or "",
                                profile_dir=str(TIKTOK_PROFILES[slot]),
                                auto_post=True,
                                progress_cb=lambda m: cb(f"[Kênh {slot}] {m}"),
                            )

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        u1 = pool.submit(_up_slot, 1, res["output_path"], cap1 or "")
                        u2 = pool.submit(_up_slot, 2, v2["output_path"], cap2 or "")
                        err_msgs = []
                        try:
                            r1 = u1.result()
                            res["tiktok_posted"] = bool(r1.get("posted"))
                        except Exception as e1:
                            res["tiktok_posted"] = False
                            err_msgs.append(f"Kênh 1: {e1}")
                        try:
                            r2 = u2.result()
                            res["tiktok_posted_2"] = bool(r2.get("posted"))
                        except Exception as e2:
                            res["tiktok_posted_2"] = False
                            err_msgs.append(f"Kênh 2: {e2}")
                        if err_msgs:
                            res["upload_warnings"] = " | ".join(err_msgs)
                else:
                    chosen_cap = res.get("ad_post") if auto_upload_source == "ad_post" else res.get("post_caption")
                    with profile_locks[1]:
                        upload_res = upload_to_tiktok(
                            video_path=res["output_path"],
                            caption=chosen_cap or "",
                            profile_dir=str(TIKTOK_PROFILES[1]),
                            auto_post=True,
                            progress_cb=cb,
                        )
                    res["tiktok_posted"] = bool(upload_res.get("posted"))

            jobs[job_id]["status"] = "done"
            jobs[job_id]["result"] = res
        except Exception as e:
            jobs[job_id]["status"] = "error"
            jobs[job_id]["error"] = str(e)
            jobs[job_id]["message"] = f"Lỗi: {e}"

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def api_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Không tìm thấy tiến trình."}), 404
    return jsonify(job)


@app.route("/api/video/<job_id>")
def api_video(job_id: str):
    job = jobs.get(job_id)
    if not job or not job.get("result"):
        return "Not found", 404
    slot = _get_slot(request.args.get("slot", 1))
    if slot == 2 and job["result"].get("variant2"):
        out_path = Path(job["result"]["variant2"]["output_path"])
    else:
        out_path = Path(job["result"]["output_path"])
    return send_from_directory(str(out_path.parent), out_path.name)


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder():
    data = request.get_json(force=True) or {}
    folder = os.path.expanduser(data.get("output_dir") or load_config().get("output_dir", DEFAULT_OUTPUT_DIR))
    os.makedirs(folder, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(folder)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", folder])
    else:
        subprocess.Popen(["xdg-open", folder])
    return jsonify({"ok": True})


@app.route("/api/reveal-file", methods=["POST"])
def api_reveal_file():
    """Open Finder (macOS) or Explorer (Windows) with the exact output MP4 file selected."""
    data = request.get_json(force=True) or {}
    file_path = os.path.expanduser((data.get("file_path") or "").strip())
    if not file_path or not os.path.exists(file_path):
        return jsonify({"error": "Không tìm thấy file video."}), 404
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", os.path.normpath(file_path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", file_path])
    else:
        subprocess.Popen(["xdg-open", str(Path(file_path).parent)])
    return jsonify({"ok": True})


@app.route("/api/tiktok/login", methods=["POST"])
def api_tiktok_login():
    data = request.get_json(silent=True) or {}
    slot = _get_slot(data.get("account_slot", 1))
    if profile_locks[slot].locked():
        return jsonify({"error": f"Trình duyệt Kênh {slot} đang bận xử lý, vui lòng chờ xong."}), 409
    try:
        msg = start_tiktok_login_browser(str(TIKTOK_PROFILES[slot]))
        return jsonify({"ok": True, "slot": slot, "message": f"[Kênh {slot}] {msg}"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/tiktok/confirm-login", methods=["POST"])
def api_tiktok_confirm_login():
    """Gracefully close login Chrome for the chosen slot, flush cookies, and verify real session cookie."""
    data = request.get_json(silent=True) or {}
    slot = _get_slot(data.get("account_slot", 1))
    if profile_locks[slot].locked():
        return jsonify({"error": f"Trình duyệt Kênh {slot} đang bận, vui lòng chờ."}), 409
    try:
        with profile_locks[slot]:
            verified = verify_tiktok_session(str(TIKTOK_PROFILES[slot]))
        cfg_key = "tiktok_logged_in_2" if slot == 2 else "tiktok_logged_in"
        save_config({cfg_key: verified})
        if verified:
            return jsonify({
                "ok": True,
                "slot": slot,
                "logged_in": True,
                "message": f"✅ Kênh {slot}: Đã xác thực & lưu phiên đăng nhập TikTok thành công!",
            })
        return jsonify({
            "ok": True,
            "slot": slot,
            "logged_in": False,
            "message": f"⚠️ Kênh {slot}: Chưa thấy cookie đăng nhập. Anh bấm mở Chrome Kênh {slot}, quét mã QR vào TikTok Studio rồi bấm Lưu & Kiểm tra lại nhé!",
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/tiktok/upload", methods=["POST"])
def api_tiktok_upload():
    data = request.get_json(force=True) or {}
    slot = _get_slot(data.get("account_slot", 1))
    if profile_locks[slot].locked():
        return jsonify({"error": f"Trình duyệt Kênh {slot} đang bận xử lý video khác, vui lòng chờ xong."}), 409

    video_path = os.path.expanduser((data.get("video_path") or "").strip())
    caption = (data.get("caption") or "").strip()
    auto_post = bool(data.get("auto_post", True))

    if not video_path or not os.path.exists(video_path):
        return jsonify({"error": "Không tìm thấy file video để đăng."}), 400

    job_id = f"up{slot}_" + str(uuid.uuid4())[:8]
    jobs[job_id] = {"status": "running", "message": f"[Kênh {slot}] Đang mở TikTok Studio...", "logs": [], "result": None, "error": None}

    def worker():
        def cb(msg: str):
            jobs[job_id]["message"] = f"[Kênh {slot}] {msg}"
            jobs[job_id]["logs"].append(msg)
        try:
            with profile_locks[slot]:
                res = upload_to_tiktok(
                    video_path=video_path,
                    caption=caption,
                    profile_dir=str(TIKTOK_PROFILES[slot]),
                    auto_post=auto_post,
                    progress_cb=cb,
                )
            jobs[job_id]["status"] = "done"
            jobs[job_id]["result"] = res
        except Exception as e:
            jobs[job_id]["status"] = "error"
            jobs[job_id]["error"] = str(e)
            jobs[job_id]["message"] = f"Lỗi [Kênh {slot}]: {e}"

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/tiktok/upload-dual", methods=["POST"])
def api_tiktok_upload_dual():
    """Upload Video 1 -> Channel 1 AND Video 2 -> Channel 2 in parallel!"""
    if profile_locks[1].locked() or profile_locks[2].locked():
        return jsonify({"error": "Một trong 2 trình duyệt TikTok đang bận, vui lòng chờ xong."}), 409

    data = request.get_json(force=True) or {}
    v1_path = os.path.expanduser((data.get("video1_path") or "").strip())
    cap1 = (data.get("caption1") or "").strip()
    v2_path = os.path.expanduser((data.get("video2_path") or "").strip())
    cap2 = (data.get("caption2") or "").strip()
    auto_post = bool(data.get("auto_post", True))

    if not os.path.exists(v1_path) or not os.path.exists(v2_path):
        return jsonify({"error": "Thiếu file video của Kênh 1 hoặc Kênh 2."}), 400

    job_id = "updual_" + str(uuid.uuid4())[:8]
    jobs[job_id] = {"status": "running", "message": "🚀 Đang đăng song song lên cả 2 kênh TikTok...", "logs": [], "result": None, "error": None}

    def worker():
        def cb(msg: str):
            jobs[job_id]["message"] = msg
            jobs[job_id]["logs"].append(msg)

        def _up(slot: int, vp: str, cp: str):
            with profile_locks[slot]:
                return upload_to_tiktok(
                    video_path=vp,
                    caption=cp,
                    profile_dir=str(TIKTOK_PROFILES[slot]),
                    auto_post=auto_post,
                    progress_cb=lambda m: cb(f"[Kênh {slot}] {m}"),
                )

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_up, 1, v1_path, cap1)
                f2 = pool.submit(_up, 2, v2_path, cap2)
                errs = []
                ok1 = ok2 = False
                try:
                    ok1 = bool(f1.result().get("posted") or not auto_post)
                except Exception as e1:
                    errs.append(f"Kênh 1: {e1}")
                try:
                    ok2 = bool(f2.result().get("posted") or not auto_post)
                except Exception as e2:
                    errs.append(f"Kênh 2: {e2}")

            if errs:
                jobs[job_id]["status"] = "error"
                jobs[job_id]["error"] = " | ".join(errs)
                jobs[job_id]["message"] = "⚠️ " + " | ".join(errs)
            else:
                jobs[job_id]["status"] = "done"
                jobs[job_id]["message"] = "🎉 Đã đăng song song lên CẢ 2 KÊNH TIKTOK thành công!"
                jobs[job_id]["result"] = {"ok1": ok1, "ok2": ok2}
        except Exception as e:
            jobs[job_id]["status"] = "error"
            jobs[job_id]["error"] = str(e)
            jobs[job_id]["message"] = f"Lỗi: {e}"

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"job_id": job_id})


RESTART_EXIT_CODE = 3  # CHAY_TOOL_WINDOWS.bat thấy mã này sẽ tự mở lại tool


def _restart_self():
    """Restart Flask server cleanly after self-update on macOS, Windows, and Linux."""
    script = str(BASE_DIR / "app.py")
    if sys.platform == "win32":
        if os.environ.get("TLE_LAUNCHER") == "bat":
            # File .bat sẽ mở lại tool trong cửa sổ mới (đọc file .bat mới nếu vừa được cập nhật)
            os._exit(RESTART_EXIT_CODE)
        subprocess.Popen([sys.executable, script], cwd=str(BASE_DIR))
        os._exit(0)
    else:
        os.execv(sys.executable, [sys.executable, script])


@app.route("/api/version", methods=["GET"])
def api_version():
    return jsonify(load_version_info())


@app.route("/api/update/check", methods=["GET"])
def api_update_check():
    try:
        info = check_github_update()
        return jsonify(info)
    except Exception as e:
        return jsonify({"error": f"Không kiểm tra được bản cập nhật: {e}"}), 500


@app.route("/api/update/apply", methods=["POST"])
def api_update_apply():
    busy = [j for j in jobs.values() if j.get("status") == "running"]
    if busy:
        return jsonify({"error": "Tool đang edit/đăng video. Anh chờ xong rồi bấm cập nhật lại nhé."}), 409
    try:
        res = apply_github_update()
        if not res.get("already_latest"):
            # Khởi động lại ngay sau khi trả kết quả cho trình duyệt
            threading.Timer(1.5, _restart_self).start()
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": f"Cập nhật thất bại: {e}"}), 500


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    os.makedirs(TEMP_DIR, exist_ok=True)
    os.makedirs(os.path.expanduser(load_config().get("output_dir", DEFAULT_OUTPUT_DIR)), exist_ok=True)
    print("TikTok Lao Video Editor dang chay tai: http://127.0.0.1:5055")
    app.run(host="127.0.0.1", port=5055, debug=False)
