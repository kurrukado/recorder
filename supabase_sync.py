import os
import re
import json
import time
import sys
from datetime import datetime, timezone
from typing import Optional, Union
import requests

# Import shared modules
import constants
from shared_config import get_config_value

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Use constants from shared module
_BASE_DIR = constants.BASE_DIR

def _secret_from_config(key_name: str) -> str:
    """
    Đọc bí mật từ config.json (đã .gitignore, không track trong git).
    KHÔNG hardcode key trong source: repo chạy công khai trên GitHub Actions
    thì mọi người đều đọc được key commit trong mã nguồn.
    
    Note: This function is kept for backward compatibility.
    Use get_config_value(key_name) from shared_config for new code.
    """
    return get_config_value(key_name, "")

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://jetwtqakyxjcffbwhhot.supabase.co").rstrip("/")
SUPABASE_KEY = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    or os.environ.get("SUPABASE_ANON_KEY")
    or os.environ.get("SUPABASE_KEY")
    or _secret_from_config("supabase_key")
)
STORAGE_BUCKET = "covers"
_HAS_DURATION_COLUMN = True

if not SUPABASE_KEY:
    print("[SUPABASE-SYNC] [!] Chưa có SUPABASE_KEY (env SUPABASE_SERVICE_ROLE_KEY/SUPABASE_KEY/SUPABASE_ANON_KEY "
          "hoặc khóa supabase_key trong config.json) -> đồng bộ Supabase sẽ KHÔNG hoạt động.")

def get_supabase_headers(content_type: str = "application/json", auth_key: Optional[str] = None):
    key = auth_key if auth_key is not None else SUPABASE_KEY
    headers = {
        "apikey": key,
        "Content-Type": content_type,
    }
    if key and not str(key).startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    return headers

def fetch_recording_preferences() -> Optional[dict]:
    """None means unavailable; never confuse a failed read with everyone enabled."""
    if not SUPABASE_KEY:
        return None
    try:
        url = f"{SUPABASE_URL}/rest/v1/tiktok_streamers?select=username,recording_enabled"
        with requests.get(url, headers=get_supabase_headers(), timeout=10) as res:
            if res.status_code == 200 and isinstance(res.json(), list):
                return {
                    d["username"].strip().replace("@", "").lower(): d["recording_enabled"]
                    for d in res.json()
                    if d.get("username") and isinstance(d.get("recording_enabled"), bool)
                }
            print(f"[SUPABASE-SYNC] Không đọc được cài đặt ghi hình (HTTP {res.status_code}); kiểm tra migration recording_enabled.")
    except requests.RequestException as error:
        print(f"[SUPABASE-SYNC] Lỗi đọc cài đặt ghi hình: {type(error).__name__}")
    return None


def fetch_streamers_from_supabase() -> Optional[list]:
    """Đọc danh sách streamer đang theo dõi trực tiếp từ table 'tiktok_streamers'. Trả về list nếu thành công, None nếu lỗi/offline."""
    if not SUPABASE_KEY:
        return None
    try:
        headers = get_supabase_headers()
        url = f"{SUPABASE_URL}/rest/v1/tiktok_streamers?select=username&order=id.desc"
        with requests.get(url, headers=headers, timeout=10) as res:
            if res.status_code == 200:
                data = res.json()
                if isinstance(data, list):
                    return [d["username"].strip().replace("@", "").lower() for d in data if "username" in d and d["username"]]
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Lỗi nạp streamers từ Supabase: {e}")
    return None

def fetch_streamers_details_from_supabase() -> Optional[list]:
    """Đọc toàn bộ thông tin và trạng thái live/record của các streamer từ table 'tiktok_streamers'. Trả về list nếu thành công, None nếu lỗi/offline."""
    if not SUPABASE_KEY:
        return None
    try:
        headers = get_supabase_headers()
        url = f"{SUPABASE_URL}/rest/v1/tiktok_streamers?select=*&order=id.desc"
        with requests.get(url, headers=headers, timeout=10) as res:
            if res.status_code == 200:
                data = res.json()
                if isinstance(data, list):
                    result = []
                    for d in data:
                        u = d.get("username", "").strip().replace("@", "").lower()
                        if u:
                            is_rec = bool(d.get("is_recording") or d.get("status") == "recording")
                            is_liv = bool(d.get("is_live") or d.get("status") in ("live", "recording") or is_rec)
                            result.append({
                                "id": d.get("id"),
                                "username": u,
                                "recording_enabled": d.get("recording_enabled", True),
                                "is_live": is_liv,
                                "is_recording": is_rec,
                                "room_id": d.get("room_id") or None,
                                "nickname": d.get("nickname") or None,
                                "avatar_thumb": d.get("avatar_thumb") or None,
                                "status": d.get("status") or ("recording" if is_rec else ("live" if is_liv else "offline")),
                                "is_account_deleted": bool(d.get("is_account_deleted") or d.get("status") == "deleted"),
                                "created_at": d.get("created_at") or None,
                                "last_live_at": d.get("last_live_at") or None,
                                "updated_at": d.get("updated_at") or None,
                            })
                    return result
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Lỗi nạp streamers chi tiết từ Supabase: {e}")
    return None

def rename_streamer_supabase(old_user: str, new_user: str) -> bool:
    """
    Khi streamer đổi @ (username) trên TikTok:
    Tự động cập nhật username mới trong bảng tiktok_streamers và tiktok_recordings trên Supabase.
    """
    old_user = old_user.strip().replace("@", "").lower()
    new_user = new_user.strip().replace("@", "").lower()
    if not old_user or not new_user or old_user == new_user:
        return False
    try:
        headers = get_supabase_headers()
        now_iso = datetime.now(timezone.utc).isoformat()
        # 1. Cập nhật bảng tiktok_streamers (thay username cũ bằng username mới)
        url_st = f"{SUPABASE_URL}/rest/v1/tiktok_streamers?username=eq.{old_user}"
        payload_st = {
            "username": new_user,
            "is_account_deleted": False,
            "updated_at": now_iso
        }
        res_st = requests.patch(url_st, headers=headers, json=payload_st, timeout=10)

        # 2. Cập nhật bảng tiktok_recordings (đổi username cũ sang mới để web xem video cũ không bị mất)
        url_rec = f"{SUPABASE_URL}/rest/v1/tiktok_recordings?username=eq.{old_user}"
        payload_rec = {"username": new_user}
        requests.patch(url_rec, headers=headers, json=payload_rec, timeout=10)

        print(f"[SUPABASE-SYNC] [✓] Đã tự động cập nhật username từ @{old_user} sang @{new_user} trên Supabase!")
        return res_st.status_code in (200, 204)
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Lỗi đổi tên streamer từ @{old_user} sang @{new_user}: {e}")
        return False

def update_streamer_status_supabase(user: str, is_live: Optional[bool] = None, is_recording: Optional[bool] = None,
                                   room_id: Optional[str] = None, nickname: Optional[str] = None,
                                   avatar_thumb: Optional[str] = None, status: Optional[str] = None,
                                   is_account_deleted: Optional[bool] = None) -> bool:
    """Cập nhật trạng thái trực tiếp của streamer vào Supabase DB."""
    try:
        user = user.strip().replace("@", "").lower()
        if not user:
            return False
        payload = {"updated_at": datetime.now(timezone.utc).isoformat()}

        # Nếu streamer đang live hoặc đang quay, 100% tài khoản đó KHÔNG THỂ bị xóa
        if is_live or is_recording:
            payload["is_account_deleted"] = False

        if is_account_deleted is not None:
            payload["is_account_deleted"] = bool(is_account_deleted)
            if is_account_deleted:
                payload["status"] = "deleted"
                payload["is_live"] = False
                payload["is_recording"] = False
                payload["room_id"] = None
            else:
                if status == "deleted":
                    payload["status"] = "offline"

        if is_live is not None and not payload.get("is_account_deleted"):
            payload["is_live"] = is_live
            if is_live:
                payload["last_live_at"] = payload["updated_at"]
        if is_recording is not None and not payload.get("is_account_deleted"):
            payload["is_recording"] = is_recording
        if room_id is not None and not payload.get("is_account_deleted"):
            payload["room_id"] = str(room_id) if room_id else None
        elif ((is_live is False and is_recording is False) or status == "offline") and not payload.get("is_account_deleted"):
            payload["room_id"] = None
        if nickname is not None:
            payload["nickname"] = nickname
        if avatar_thumb is not None:
            payload["avatar_thumb"] = avatar_thumb
        if status is not None and not (payload.get("is_account_deleted") and status != "deleted"):
            payload["status"] = status
        elif not payload.get("is_account_deleted"):
            if is_recording:
                payload["status"] = "recording"
            elif is_live:
                payload["status"] = "live"
            elif is_live is False and is_recording is False:
                payload["status"] = "offline"

        headers = get_supabase_headers()
        url = f"{SUPABASE_URL}/rest/v1/tiktok_streamers?username=eq.{user}"
        with requests.patch(url, headers=headers, json=payload, timeout=8) as res:
            return res.status_code in (200, 204)
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Lỗi cập nhật trạng thái @{user} lên Supabase: {e}")
        return False

def get_active_recordings_from_supabase(as_details: bool = False) -> list:
    """Lấy danh sách các username (hoặc dict chi tiết gồm username và updated_at) hiện đang được ghi hình từ Supabase DB."""
    try:
        headers = get_supabase_headers()
        url = f"{SUPABASE_URL}/rest/v1/tiktok_streamers?or=(is_recording.eq.true,status.eq.recording)&select=username,updated_at"
        with requests.get(url, headers=headers, timeout=8) as res:
            if res.status_code == 200:
                data = res.json()
                if isinstance(data, list):
                    if as_details:
                        return [{
                            "username": d["username"].strip().replace("@", "").lower(),
                            "updated_at": d.get("updated_at")
                        } for d in data if "username" in d and d["username"]]
                    return [d["username"].strip().replace("@", "").lower() for d in data if "username" in d and d["username"]]
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Lỗi đọc active recordings từ Supabase: {e}")
    return []

def add_streamer_to_supabase(user: str) -> bool:
    """Thêm streamer vào table 'tiktok_streamers' trên Supabase."""
    try:
        user = user.strip().replace("@", "").lower()
        if not user:
            return False
        headers = get_supabase_headers()
        headers["Prefer"] = "resolution=merge-duplicates"
        url = f"{SUPABASE_URL}/rest/v1/tiktok_streamers"
        with requests.post(url, headers=headers, json={"username": user}, timeout=10) as res:
            return res.status_code in (200, 201, 204)
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Lỗi thêm streamer vào Supabase: {e}")
        return False

def clean_filename(filename: str) -> str:
    """Loại bỏ phần mở rộng file để lấy base name sạch sẽ"""
    base = os.path.basename(filename)
    clean = re.sub(r'\.(mp4|jpg|jpeg|png|webp)$', '', base, flags=re.IGNORECASE)
    return clean

def upload_thumbnail_to_supabase(*args, **kwargs) -> Optional[str]:
    """
    Tải ảnh thumbnail lên Supabase Storage bucket 'covers/record-thumbnails/{user}/{clean_name}.jpg'.
    Hỗ trợ thumb_source là:
    - Đường dẫn file cục bộ (str)
    - Dữ liệu bytes ảnh (bytes)
    - URL ảnh tải từ web/drive (str bắt đầu bằng http)
    Hỗ trợ cả hai kiểu gọi:
    1. upload_thumbnail_to_supabase(thumb_source, user, filename)
    2. upload_thumbnail_to_supabase(user, filename, thumb_source=...)
    Trả về URL công khai Supabase CDN nếu thành công.
    """
    thumb_source = kwargs.get("thumb_source")
    user = kwargs.get("user")
    filename = kwargs.get("filename")
    auth_key = kwargs.get("auth_key", SUPABASE_KEY)

    if len(args) == 3:
        thumb_source, user, filename = args[0], args[1], args[2]
    elif len(args) == 2:
        if thumb_source is not None:
            user, filename = args[0], args[1]
        else:
            thumb_source, user = args[0], args[1]
    elif len(args) == 1:
        if thumb_source is None:
            thumb_source = args[0]
        elif user is None:
            user = args[0]

    try:
        user = str(user or "").strip().replace("@", "").lower()
        base_name = clean_filename(str(filename or ""))
        storage_path = f"record-thumbnails/{user}/{base_name}.jpg"
        target_upload_url = f"{SUPABASE_URL}/storage/v1/object/{STORAGE_BUCKET}/{storage_path}"

        img_bytes = None

        if isinstance(thumb_source, bytes):
            img_bytes = thumb_source
        elif isinstance(thumb_source, str):
            if thumb_source.startswith("http://") or thumb_source.startswith("https://"):
                resp = requests.get(thumb_source, timeout=15)
                try:
                    if resp.status_code == 200 and len(resp.content) > 200:
                        img_bytes = resp.content
                finally:
                    resp.close()
            elif os.path.exists(thumb_source) and os.path.getsize(thumb_source) > 200:
                with open(thumb_source, "rb") as f:
                    img_bytes = f.read()
            elif thumb_source.startswith("gdrive:"):
                # ponytail: Tải thumbnail từ Google Drive API chính ngạch qua Access Token (alt=media)
                drive_id = thumb_source.replace("gdrive:", "").strip()
                try:
                    import gdrive_manager
                    tok = gdrive_manager.get_access_token()
                    if tok and drive_id:
                        d_url = f"https://www.googleapis.com/drive/v3/files/{drive_id}?alt=media"
                        with requests.get(d_url, headers={"Authorization": f"Bearer {tok}"}, timeout=15) as d_res:
                            if d_res.status_code == 200 and len(d_res.content) > 200:
                                img_bytes = d_res.content
                except Exception:
                    pass

        if not img_bytes or len(img_bytes) < 200:
            print(f"[SUPABASE-SYNC] [!] Không thể đọc dữ liệu ảnh thumbnail cho {user}/{filename}")
            return None

        headers = {
            "apikey": auth_key,
            "Content-Type": "image/jpeg",
            "x-upsert": "true"
        }
        if not auth_key.startswith("sb_secret_"):
            headers["Authorization"] = f"Bearer {auth_key}"

        for attempt in range(3):
            res = None
            try:
                res = requests.post(target_upload_url, headers=headers, data=img_bytes, timeout=20)
                if res.status_code in (200, 201):
                    public_url = f"{SUPABASE_URL}/storage/v1/object/public/{STORAGE_BUCKET}/{storage_path}"
                    print(f"[SUPABASE-SYNC] [✓] Đã tải thumbnail lên Supabase Storage: {storage_path}")
                    return public_url
                else:
                    print(f"[SUPABASE-SYNC] [!] Lỗi upload Supabase Storage (lần {attempt+1}/3, status {res.status_code}): {res.text}")
            except Exception as req_err:
                print(f"[SUPABASE-SYNC] [!] Ngoại lệ upload thumbnail (lần {attempt+1}/3): {req_err}")
            finally:
                if res is not None and hasattr(res, "close"):
                    res.close()
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
        return None
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Ngoại lệ khi upload thumbnail lên Supabase: {e}")
        return None

sync_thumbnail_to_supabase = upload_thumbnail_to_supabase

def sync_recording_to_supabase(
    user: str,
    filename: str,
    size_bytes: int = 0,
    recorded_at: Optional[str] = None,
    created_at: Optional[str] = None,
    thumb_source: Optional[Union[str, bytes]] = None,
    existing_thumb_url: Optional[str] = None,
    download_url: Optional[str] = None,
    cdn_download_url: Optional[str] = None,
    drive_file_id: Optional[str] = None,
    drive_thumb_id: Optional[str] = None,
    duration_seconds: Optional[float] = None,
    source: str = "cloud_daemon"
) -> bool:
    """
    Đồng bộ hoàn chỉnh 1 bản ghi video vào Supabase Storage (ảnh) và PostgREST table 'tiktok_recordings'.
    """
    try:
        user = user.strip().replace("@", "").lower()
        fname = os.path.basename(filename)
        if not fname.endswith(".mp4"):
            fname = f"{fname}.mp4"

        # Từ chối lưu các video rác lỗi 0:00s hoặc 0-byte (< 250 KB)
        if not size_bytes or int(size_bytes) < 250 * 1024:
            print(f"[SUPABASE-SYNC] [!] Từ chối đồng bộ video lỗi dung lượng nhỏ ({size_bytes} bytes): {fname}")
            return False

        if not recorded_at:
            m = re.search(r"(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})", fname)
            if m:
                d_str, t_str = m.groups()
                recorded_at = f"{d_str} {t_str.replace('-', ':')}"
            else:
                try:
                    from recorder_core import get_now_local
                    recorded_at = get_now_local().strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    from datetime import timedelta
                    recorded_at = datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M:%S")

        final_thumb_url = existing_thumb_url
        if thumb_source:
            uploaded_url = upload_thumbnail_to_supabase(thumb_source, user, fname)
            if uploaded_url:
                final_thumb_url = uploaded_url
        elif not final_thumb_url and drive_thumb_id:
            # ponytail: Nếu chưa có thumbnail nhưng có drive_thumb_id, tải trực tiếp từ Drive lên Supabase Storage
            uploaded_url = upload_thumbnail_to_supabase(f"gdrive:{drive_thumb_id}", user, fname)
            if uploaded_url:
                final_thumb_url = uploaded_url

        if not download_url:
            download_url = f"/api/download/{user}/{fname}"

        if not drive_file_id:
            try:
                import gdrive_manager
                t_lookup = gdrive_manager.get_access_token()
                if t_lookup:
                    safe_fname = fname.replace("\\", "\\\\").replace("'", "\\'")
                    q_lookup = f"name = '{safe_fname}' and trashed = false"
                    u_lookup = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q_lookup)}&fields=files(id)"
                    r_lookup = requests.get(u_lookup, headers={"Authorization": f"Bearer {t_lookup}"}, timeout=8)
                    if r_lookup.status_code == 200:
                        f_list = r_lookup.json().get("files", [])
                        if f_list and f_list[0].get("id"):
                            drive_file_id = f_list[0].get("id")
            except Exception:
                pass

        if not cdn_download_url and drive_file_id:
            cdn_download_url = f"https://drive.usercontent.google.com/download?id={drive_file_id}&export=download&authuser=0&confirm=t"

        size_mb = round(float(size_bytes) / (1024 * 1024), 2) if size_bytes else 0.0

        row_data = {
            "filename": fname,
            "username": user,
            "size_bytes": int(size_bytes),
            "size_mb": size_mb,
            "recorded_at": recorded_at,
            # Dùng recorded_at (rút từ tên file -> CỐN ĐỊNH giữa các lần re-sync) thay vì
            # thời điểm sync: nếu gửi datetime.now(), mỗi lần re-sync sẽ ghi đè
            # created_at của bản ghi gốc bằng thời điểm đồng bộ.
            "created_at": created_at or recorded_at,
            "download_url": download_url,
            "source": source
        }
        # Chỉ gửi các cột nullable khi CÓ GIÁ TRỊ.
        # Với Prefer: resolution=merge-duplicates, cột không có trong payload sẽ GIỮ NGUYÊN giá trị cũ;
        # gửi null sẽ ghi đè đè lên thumbnail_url / drive_file_id đã lưu tốt từ lần sync trước
        # (đặc biệt nguy hiểm khi re-sync và upload thumbnail tạm thời thất bại do rate limit).
        for key, val in (
            ("thumbnail_url", final_thumb_url),
            ("cdn_download_url", cdn_download_url),
            ("drive_file_id", drive_file_id),
            ("drive_thumb_id", drive_thumb_id),
        ):
            if val:
                row_data[key] = val

        global _HAS_DURATION_COLUMN
        if _HAS_DURATION_COLUMN and duration_seconds and float(duration_seconds) > 0:
            row_data["duration_seconds"] = int(round(float(duration_seconds)))

        rest_url = f"{SUPABASE_URL}/rest/v1/tiktok_recordings?on_conflict=filename"
        headers = get_supabase_headers("application/json")
        headers["Prefer"] = "resolution=merge-duplicates,return=representation"

        attempt = 0
        while attempt < 3:
            res = None
            try:
                res = requests.post(rest_url, headers=headers, json=[dict(row_data)], timeout=15)
                if res.status_code in (200, 201):
                    print(f"[SUPABASE-SYNC] [✓] Đã upsert video vào Supabase DB: {fname}")
                    return True
                if (res.status_code == 400 and "duration_seconds" in (res.text or "")
                        and "duration_seconds" in row_data):
                    _HAS_DURATION_COLUMN = False
                    row_data.pop("duration_seconds", None)
                    print(f"[SUPABASE-SYNC] [i] Bảng tiktok_recordings chưa có cột duration_seconds — tự bỏ qua cột này và thử lại ngay: {fname}")
                    continue
                else:
                    print(f"[SUPABASE-SYNC] [!] Lỗi upsert Supabase DB (lần {attempt+1}/3, status {res.status_code}): {res.text}")
            except Exception as req_err:
                print(f"[SUPABASE-SYNC] [!] Ngoại lệ upsert Supabase (lần {attempt+1}/3): {req_err}")
            finally:
                if res is not None and hasattr(res, "close"):
                    res.close()
            attempt += 1
            if attempt < 3:
                time.sleep(1.0 * attempt)
        return False
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Ngoại lệ khi đồng bộ video lên Supabase: {e}")
        return False

def delete_streamer_data_supabase(user: str) -> bool:
    """
    Xóa toàn bộ bản ghi video của streamer trong table 'tiktok_recordings',
    xóa streamer trong table 'tiktok_streamers', và dọn dẹp ảnh thumbnail trong Supabase Storage.
    """
    if not SUPABASE_KEY:
        return True
    try:
        user = user.strip().replace("@", "").lower()
        headers = get_supabase_headers("application/json")

        # 1. Xóa toàn bộ video của user trong table tiktok_recordings (cả user và @user)
        rec_url = f"{SUPABASE_URL}/rest/v1/tiktok_recordings?username=in.({user},@{user})"
        ok_rec = False
        try:
            with requests.delete(rec_url, headers=headers, timeout=10) as res_rec:
                ok_rec = res_rec.status_code in (200, 204)
                if ok_rec:
                    print(f"[SUPABASE-SYNC] [✓] Đã xóa toàn bộ video của @{user} trong tiktok_recordings")
                else:
                    print(f"[SUPABASE-SYNC] [!] Lỗi xóa tiktok_recordings ({res_rec.status_code}): {res_rec.text}")
        except Exception as rec_err:
            print(f"[SUPABASE-SYNC] [!] Ngoại lệ khi xóa tiktok_recordings: {rec_err}")

        # 2. Xóa streamer trong table tiktok_streamers (cả user và @user)
        usr_url = f"{SUPABASE_URL}/rest/v1/tiktok_streamers?username=in.({user},@{user})"
        ok_usr = False
        try:
            with requests.delete(usr_url, headers=headers, timeout=10) as res_usr:
                ok_usr = res_usr.status_code in (200, 204)
                if ok_usr:
                    print(f"[SUPABASE-SYNC] [✓] Đã xóa streamer @{user} trong tiktok_streamers")
                else:
                    print(f"[SUPABASE-SYNC] [!] Lỗi xóa tiktok_streamers ({res_usr.status_code}): {res_usr.text}")
        except Exception as usr_err:
            print(f"[SUPABASE-SYNC] [!] Ngoại lệ khi xóa tiktok_streamers: {usr_err}")

        # 3. Dọn dẹp ảnh thumbnail trong Supabase Storage bucket 'covers/record-thumbnails/{user}/'
        ok_storage = True
        try:
            list_url = f"{SUPABASE_URL}/storage/v1/object/list/{STORAGE_BUCKET}"
            del_url = f"{SUPABASE_URL}/storage/v1/object/{STORAGE_BUCKET}"
            all_prefixes = []
            max_pages = 50
            offset = 0
            limit = 100

            # Phase 1 (List All): Read-only pagination loop
            while max_pages > 0:
                max_pages -= 1
                payload = {
                    "prefix": f"record-thumbnails/{user}/",
                    "limit": limit,
                    "offset": offset
                }
                with requests.post(list_url, headers=headers, json=payload, timeout=10) as list_res:
                    if list_res.status_code != 200:
                        print(f"[SUPABASE-SYNC] [!] Lỗi liệt kê Storage thumbnail ({list_res.status_code}): {list_res.text}")
                        ok_storage = False
                        break
                    items = list_res.json()
                    if not items or not isinstance(items, list):
                        break
                    prefixes = [f"record-thumbnails/{user}/{item['name']}" for item in items if 'name' in item]
                    all_prefixes.extend(prefixes)
                    offset += len(items)
                    if len(items) < limit:
                        break

            # Phase 2 (Batch Delete): Delete all collected prefixes in batches of 100
            if all_prefixes:
                del_headers = get_supabase_headers("application/json")
                for i in range(0, len(all_prefixes), limit):
                    chunk = all_prefixes[i:i + limit]
                    with requests.delete(del_url, headers=del_headers, json={"prefixes": chunk}, timeout=10) as del_thumb_res:
                        if del_thumb_res.status_code in (200, 204):
                            print(f"[SUPABASE-SYNC] [✓] Đã xóa {len(chunk)} thumbnail của @{user} trong Storage")
                        else:
                            print(f"[SUPABASE-SYNC] [!] Lỗi xóa Storage thumbnail ({del_thumb_res.status_code}): {del_thumb_res.text}")
                            ok_storage = False
        except Exception as st_err:
            print(f"[SUPABASE-SYNC] [!] Lỗi dọn dẹp Storage thumbnail: {st_err}")
            ok_storage = False

        return ok_rec and ok_usr and ok_storage
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Ngoại lệ khi xóa dữ liệu streamer {user} trên Supabase: {e}")
        return False

def delete_thumbnails_from_supabase(user: str, filenames: Union[list, str]) -> bool:
    """
    Xóa danh sách ảnh thumbnail của các video tương ứng trong Supabase Storage bucket 'covers/record-thumbnails/{user}/{clean_name}.jpg'.
    Hỗ trợ cả single filename (str) và batch filenames (list).
    Tự động chuẩn hóa username, xử lý extension .mp4 -> .jpg, chia nhỏ batch <= 100 và xác thực HTTP 200/204.
    """
    if not user:
        return False
    user = str(user).strip().replace("@", "").lower()
    if not user:
        return False

    if isinstance(filenames, str):
        filenames = [filenames]
    if not filenames or not isinstance(filenames, (list, tuple, set)):
        return False

    try:
        raw_prefixes = [
            f"record-thumbnails/{user}/{clean_filename(str(fn).strip())}.jpg"
            for fn in filenames
            if fn and clean_filename(str(fn).strip())
        ]
        prefixes = list(dict.fromkeys(raw_prefixes))
        if not prefixes:
            return True

        del_url = f"{SUPABASE_URL}/storage/v1/object/{STORAGE_BUCKET}"
        del_headers = get_supabase_headers("application/json")
        all_ok = True
        limit = 100

        for i in range(0, len(prefixes), limit):
            chunk = prefixes[i:i + limit]
            with requests.delete(del_url, headers=del_headers, json={"prefixes": chunk}, timeout=10) as res:
                if res.status_code in (200, 204):
                    print(f"[SUPABASE-SYNC] [✓] Đã xóa {len(chunk)} thumbnail của @{user} trong Supabase Storage")
                else:
                    print(f"[SUPABASE-SYNC] [!] Lỗi xóa thumbnail trong Storage (HTTP {res.status_code}): {res.text}")
                    all_ok = False

        return all_ok
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Lỗi xóa thumbnail trong Storage: {e}")
        return False


def delete_recordings_from_supabase(user: str, filenames: Union[list, str]) -> bool:
    """
    Xóa danh sách bản ghi video lẻ đã được gộp khỏi bảng 'tiktok_recordings'
    (chia lô tối đa 50 filename mỗi request) và dọn thumbnail tương ứng trong Storage 'covers'.
    """
    user = str(user or "").strip().replace("@", "").lower()
    if isinstance(filenames, str):
        filenames = [filenames]
    if not filenames or not isinstance(filenames, (list, tuple, set)):
        return False

    clean_list = list(dict.fromkeys(
        str(fn).strip() for fn in filenames if fn and str(fn).strip()
    ))
    if not clean_list:
        return True

    try:
        headers = get_supabase_headers("application/json")
        all_ok = True
        chunk_size = 50  # AGENTS.md: Chia .in() tối đa 50 ID mỗi lô

        for i in range(0, len(clean_list), chunk_size):
            chunk = clean_list[i:i + chunk_size]
            encoded_items = ",".join(
                requests.utils.quote(f'"{fn.replace(chr(34), "")}"', safe="")
                for fn in chunk
            )
            del_url = f"{SUPABASE_URL}/rest/v1/tiktok_recordings?filename=in.({encoded_items})"
            with requests.delete(del_url, headers=headers, timeout=15) as res:
                if res.status_code in (200, 204):
                    print(f"[SUPABASE-SYNC] [✓] Đã xóa {len(chunk)} bản ghi cũ của @{user} trong tiktok_recordings")
                else:
                    print(f"[SUPABASE-SYNC] [!] Lỗi xóa bản ghi cũ tiktok_recordings ({res.status_code}): {res.text}")
                    all_ok = False

        if user:
            delete_thumbnails_from_supabase(user, clean_list)

        return all_ok
    except Exception as e:
        print(f"[SUPABASE-SYNC] [!] Ngoại lệ khi xóa danh sách bản ghi cũ trên Supabase: {e}")
        return False



