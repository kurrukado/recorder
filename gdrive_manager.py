import hashlib
import os
import sys
import json
import re
import time
import threading
import requests

# Import shared modules
import constants
from shared_config import load_config, save_config

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Use constants from shared module
BASE_DIR = constants.BASE_DIR
CONFIG_FILE = constants.CONFIG_FILE

CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")

_CACHED_ACCESS_TOKEN = {"token": None, "expires_at": 0}
_TOKEN_LOCK = threading.Lock()
_FOLDER_CACHE = {}
_FOLDER_CACHE_LOCK = threading.Lock()
_DRIVE_STATUS_LOCK = threading.Lock()

# Gộp các heartbeat "đang ghi" trùng lặp để tiết kiệm Google Drive API quota.
# Mỗi lần ghi active_recordings.json tốn 2-3 request (GET list + GET content + PATCH).
# Trong lúc chờ xác nhận offline, worker gọi lại mỗi 15s -> trước đây có thể tới ~20 lần
# cho 1 streamer cho 1 lần chờ. Ngưỡng này giữ heartbeat vẫn "tươi" (TTL dedup 45s) mà
# giảm mạnh số request. Chỉ áp dụng cho is_recording=True; việc GỠ trạng thái luôn ghi ngay.
_HEARTBEAT_MIN_INTERVAL = 30.0
_LAST_HEARTBEAT_TS = 0.0
_LAST_HEARTBEAT_KEY = None

def evict_folder_cache(folder_id=None, folder_name=None):
    """Xóa các mục cache thư mục khỏi _FOLDER_CACHE khi bị xóa hoặc vô hiệu."""
    with _FOLDER_CACHE_LOCK:
        if folder_id:
            keys_to_del = [k for k, v in _FOLDER_CACHE.items() if v == folder_id]
            for k in keys_to_del:
                _FOLDER_CACHE.pop(k, None)
        if folder_name:
            keys_to_del = [k for k in _FOLDER_CACHE if k[0] == folder_name]
            for k in keys_to_del:
                _FOLDER_CACHE.pop(k, None)

# load_config() is imported from shared_config.py

def get_access_token(force_refresh=False):
    with _TOKEN_LOCK:
        now = time.time()
        # ponytail: Chống stampede khi nhiều thread đồng thời gặp 401 và force_refresh
        if _CACHED_ACCESS_TOKEN["token"] and now < _CACHED_ACCESS_TOKEN["expires_at"]:
            if not force_refresh or (_CACHED_ACCESS_TOKEN.get("last_refreshed_at", 0) > now - 10):
                return _CACHED_ACCESS_TOKEN["token"]

        cfg = load_config()
        refresh_token = (
            os.environ.get("GDRIVE_REFRESH_TOKEN")
            or os.environ.get("GOOGLE_DRIVE_REFRESH_TOKEN")
            or cfg.get("gdrive_refresh_token")
        )
        if not refresh_token:
            return None

        client_id = (
            os.environ.get("GOOGLE_CLIENT_ID")
            or os.environ.get("GOOGLE_DRIVE_CLIENT_ID")
            or cfg.get("google_client_id")
            or CLIENT_ID
        )
        client_secret = (
            os.environ.get("GOOGLE_CLIENT_SECRET")
            or os.environ.get("GOOGLE_DRIVE_CLIENT_SECRET")
            or cfg.get("google_client_secret")
            or CLIENT_SECRET
        )

        url = "https://oauth2.googleapis.com/token"
        data = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token"
        }
        try:
            res = requests.post(url, data=data, timeout=15)
            if res.status_code == 200:
                res_data = res.json()
                token = res_data.get("access_token")
                expires_in = res_data.get("expires_in", 3600)
                _CACHED_ACCESS_TOKEN["token"] = token
                _CACHED_ACCESS_TOKEN["expires_at"] = now + max(expires_in - 300, 60)
                _CACHED_ACCESS_TOKEN["last_refreshed_at"] = now
                return token
            elif cfg.get("gdrive_refresh_token") and refresh_token != cfg.get("gdrive_refresh_token"):
                # Tự động thử lại với refresh_token trong config.json nếu token từ biến môi trường bị lỗi
                data["refresh_token"] = cfg.get("gdrive_refresh_token")
                res_retry = requests.post(url, data=data, timeout=15)
                if res_retry.status_code == 200:
                    res_data = res_retry.json()
                    token = res_data.get("access_token")
                    expires_in = res_data.get("expires_in", 3600)
                    _CACHED_ACCESS_TOKEN["token"] = token
                    _CACHED_ACCESS_TOKEN["expires_at"] = now + max(expires_in - 300, 60)
                    _CACHED_ACCESS_TOKEN["last_refreshed_at"] = now
                    return token
                else:
                    print(f"[!] Lỗi khi lấy Access Token từ Google (kể cả config.json): {res_retry.text}")
            else:
                print(f"[!] Lỗi khi lấy Access Token từ Google: {res.text}")
        except Exception as e:
            print(f"[!] Lỗi kết nối Google OAuth: {e}")
        return None

def find_or_create_folder(folder_name, parent_id=None, access_token=None, create=True):
    cache_key = (folder_name, parent_id)
    with _FOLDER_CACHE_LOCK:
        if cache_key in _FOLDER_CACHE:
            return _FOLDER_CACHE[cache_key]

    if not access_token:
        access_token = get_access_token()
    if not access_token:
        if not create:
            return None
        raise ValueError("Chưa có Access Token Google Drive!")

    headers = {"Authorization": f"Bearer {access_token}"}
    safe_folder_name = folder_name.replace("\\", "\\\\").replace("'", "\\'")
    q = f"name = '{safe_folder_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    if parent_id:
        q += f" and '{parent_id}' in parents"

    url = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q)}&fields=files(id,name)"
    # QUAN TRỌNG: phân biệt "không tìm thấy" với "tra cứu thất bại (429/500/timeout)".
    # Trước đây lỗi lookup rơi thẳng vào nhánh TẠO MỚI -> Drive cho phép trùng tên
    # -> video bị chia đôi vào 2 thư mục tiktok-record/<user>/ và biến mất khỏi website.
    lookup_error = None
    for lookup_attempt in range(3 if create else 1):
        lookup_error = None
        try:
            with requests.get(url, headers=headers, timeout=10) as res:
                if res.status_code == 200:
                    files = res.json().get("files", [])
                    if files:
                        fid = files[0]["id"]
                        with _FOLDER_CACHE_LOCK:
                            _FOLDER_CACHE[cache_key] = fid
                        return fid
                    lookup_error = None  # 200 + rỗng = THẬT SỰ chưa tồn tại
                    break
                lookup_error = f"HTTP {res.status_code}"
        except Exception as ex:
            lookup_error = str(ex)
        time.sleep(1.0 * (lookup_attempt + 1))

    if lookup_error:
        if not create:
            # Chế độ chỉ-đọc: trả None thay vì tạo mới / ném lỗi
            return None
        raise RuntimeError(
            f"Không tra cứu được folder '{folder_name}' trên Drive ({lookup_error}). "
            "DỪNG để tránh tạo thư mục trùng lặp làm mất dữ liệu."
        )

    if not create:
        return None

    meta = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder"
    }
    if parent_id:
        meta["parents"] = [parent_id]

    create_res = requests.post(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
        json=meta,
        timeout=15
    )
    if create_res.status_code in [200, 201]:
        fid = create_res.json()["id"]
        with _FOLDER_CACHE_LOCK:
            _FOLDER_CACHE[cache_key] = fid
        return fid
    else:
        raise RuntimeError(f"Không thể tạo folder '{folder_name}' trên Drive: {create_res.text}")

def find_folder(folder_name, parent_id=None, access_token=None):
    """
    Tra cứu thư mục trên Google Drive (Chỉ đọc, KHÔNG tự động tạo mới).
    Trả về folder_id nếu tồn tại, None nếu không tìm thấy hoặc lỗi.
    """
    return find_or_create_folder(folder_name, parent_id=parent_id, access_token=access_token, create=False)

def drive_file_checksum(path):
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1024**2), b""):
            digest.update(chunk)
    return digest.hexdigest()

def upload_file_to_drive(file_path, parent_folder_id, access_token=None, *, public=True, min_video_bytes=250 * 1024):
    if not access_token:
        access_token = get_access_token()
    if not access_token:
        return False

    file_name = os.path.basename(file_path)
    try:
        file_size = os.path.getsize(file_path)
    except OSError as size_err:
        # File biến mất giữa lúc caller kiểm tra exists() và lúc này -> trả False
        # thay vì ném FileNotFoundError làm sập worker đang ghi hình.
        print(f"  [!] Không đọc được dung lượng {file_name} (file đã biến mất?): {size_err}")
        return False
    file_size_mb = file_size / (1024 * 1024)

    # Chặn tải lên các file video MP4 dung lượng rác lỗi 0:00s
    if file_name.lower().endswith(".mp4") and file_size < min_video_bytes:
        print(f"  [!] Từ chối tải file MP4 lỗi 0:00s / dung lượng quá nhỏ ({file_size} bytes): {file_name}")
        return False

    headers = {"Authorization": f"Bearer {access_token}"}

    # Check if file already exists in this folder
    safe_file_name = file_name.replace("\\", "\\\\").replace("'", "\\'")
    q = f"name = '{safe_file_name}' and '{parent_folder_id}' in parents and trashed = false"
    check_url = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q)}&fields=files(id,size,md5Checksum)"
    try:
        c_res = requests.get(check_url, headers=headers, timeout=15)
        if c_res.status_code == 200:
            existing = c_res.json().get("files", [])
            if existing:
                drive_sz = int(existing[0].get("size", 0))
                if drive_sz == file_size:
                    if not public and existing[0].get("md5Checksum") != drive_file_checksum(file_path):
                        print(f"  [!] File lưu trữ trùng tên nhưng nội dung khác: {file_name}")
                        return False
                    print(f"  [-] File đã tồn tại toàn vẹn trên Drive: {file_name} ({file_size_mb:.2f} MB), bỏ qua.")
                    return existing[0].get("id") or False
                elif public:
                    print(f"  [!] Phát hiện file dở dang trên Drive ({drive_sz} != {file_size} bytes). Đang xóa để tải lại toàn vẹn...")
                    try:
                        requests.delete(f"https://www.googleapis.com/drive/v3/files/{existing[0]['id']}", headers=headers, timeout=10)
                    except Exception:
                        pass
                else:
                    print(f"  [!] Tên file lưu trữ đã tồn tại với dung lượng khác: {file_name}")
                    return False
        elif not public:
            print(f"  [!] Không xác minh được file lưu trữ trên Drive (mã {c_res.status_code}): {file_name}")
            return False
    except Exception:
        if not public:
            return False

    init_url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable"
    mime_type = "image/jpeg" if file_name.lower().endswith((".jpg", ".jpeg")) else "video/mp4"
    init_headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "X-Upload-Content-Type": mime_type,
        "X-Upload-Content-Length": str(file_size)
    }
    meta = {
        "name": file_name,
        "parents": [parent_folder_id]
    }

    try:
        init_res = requests.post(init_url, headers=init_headers, json=meta, timeout=30)
        if init_res.status_code == 401:
            # Token hết hạn lúc chuyển giao giữa các part -> Tự động làm mới token và thử lại ngay lập tức
            new_tok = get_access_token(force_refresh=True)
            if new_tok:
                init_headers["Authorization"] = f"Bearer {new_tok}"
                init_res = requests.post(init_url, headers=init_headers, json=meta, timeout=30)

        if init_res.status_code != 200:
            print(f"  [!] Lỗi khởi tạo upload session: {init_res.text}")
            return False

        upload_url = init_res.headers.get("Location")
        if not upload_url:
            return False

        chunk_size = 5 * 1024 * 1024  # 5MB chunks
        start_time = time.time()
        uploaded_bytes = 0

        with open(file_path, "rb") as f:
            while uploaded_bytes < file_size:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                chunk_len = len(chunk)
                end_byte = uploaded_bytes + chunk_len - 1
                headers_chunk = {
                    "Content-Range": f"bytes {uploaded_bytes}-{end_byte}/{file_size}",
                    "Content-Length": str(chunk_len)
                }

                chunk_ok = False
                put_res = None
                for attempt in range(5):
                    try:
                        put_res = requests.put(upload_url, headers=headers_chunk, data=chunk, timeout=60)
                        if put_res.status_code in (200, 201):
                            chunk_ok = True
                            uploaded_bytes += chunk_len
                            break
                        elif put_res.status_code == 308:
                            range_hdr = put_res.headers.get("Range")
                            if range_hdr and "-" in range_hdr:
                                try:
                                    last_byte = int(range_hdr.split("-")[-1])
                                    uploaded_bytes = last_byte + 1
                                    f.seek(uploaded_bytes)
                                except Exception:
                                    uploaded_bytes += chunk_len
                            else:
                                uploaded_bytes = 0
                                f.seek(0)
                            chunk_ok = True
                            break
                        elif put_res.status_code in (400, 416):
                            try:
                                q_res = requests.put(
                                    upload_url,
                                    headers={"Content-Range": f"bytes */{file_size}"},
                                    timeout=15
                                )
                                if q_res.status_code == 308:
                                    r_hdr = q_res.headers.get("Range")
                                    if r_hdr and "-" in r_hdr:
                                        last_byte = int(r_hdr.split("-")[-1])
                                        uploaded_bytes = last_byte + 1
                                    else:
                                        uploaded_bytes = 0
                                    f.seek(uploaded_bytes)
                                    put_res = q_res
                                    chunk_ok = True
                                    break
                                elif q_res.status_code in (200, 201):
                                    put_res = q_res
                                    chunk_ok = True
                                    uploaded_bytes = file_size
                                    break
                            except Exception:
                                pass
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        elif put_res.status_code == 401:
                            # Token hết hạn giữa chừng (upload lớn/queue dài) -> làm mới và thử lại ngay
                            new_tok = get_access_token(force_refresh=True)
                            if new_tok:
                                access_token = new_tok
                                headers["Authorization"] = f"Bearer {new_tok}"
                                init_headers["Authorization"] = f"Bearer {new_tok}"
                                time.sleep(1.0)
                                continue
                            time.sleep(2.0 * (attempt + 1))
                            continue
                        elif put_res.status_code in (429, 500, 502, 503, 504) or (
                            put_res.status_code == 403 and "ratelimit" in (put_res.text or "").lower()
                        ):
                            # 403 Google trả về cả rateLimitExceeded lẫn userRateLimitExceeded
                            # -> so khớp không phân biệt hoa/thường, nếu không sẽ break ngay lần thử 1.
                            time.sleep(2.0 * (attempt + 1))
                            continue
                        else:
                            print(f"\n  [!] Google Drive trả về mã {put_res.status_code}: {put_res.text}")
                            break
                    except Exception as ex:
                        print(f"\n  [!] Lỗi mạng khi upload chunk (lần thử {attempt + 1}/5): {ex}")
                        time.sleep(1.5 * (attempt + 1))

                if not chunk_ok or put_res is None:
                    print(f"\n  [!] Không thể upload chunk {uploaded_bytes}-{end_byte} sau 5 lần thử.")
                    return False
                curr_mb = uploaded_bytes / (1024 * 1024)
                pct = (uploaded_bytes / file_size) * 100
                speed = curr_mb / (time.time() - start_time + 0.001)
                sys.stdout.write(f"\r  --> Đang tải lên Drive: {file_name} ({curr_mb:.1f}/{file_size_mb:.1f} MB - {pct:.1f}%) [{speed:.2f} MB/s]")
                sys.stdout.flush()

        if put_res is None or put_res.status_code not in (200, 201):
            print(f"\n  [!] Upload chưa hoàn tất hợp lệ (mã: {put_res.status_code if put_res else 'None'})")
            return False

        print(f"\r  [✓] Đã tải lên Drive thành công: {file_name} ({file_size_mb:.2f} MB)                 ")
        f_id = None
        try:
            res_data = put_res.json()
            f_id = res_data.get("id")
        except Exception:
            pass

        if f_id:
            if public:
                try:
                    make_file_public(f_id, access_token=access_token)
                except Exception:
                    pass
            return f_id

        # Fallback: nếu response không có id, truy vấn lại Drive theo tên file vừa upload
        try:
            q_verify = f"name = '{safe_file_name}' and '{parent_folder_id}' in parents and trashed = false"
            v_url = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q_verify)}&fields=files(id)"
            v_res = requests.get(v_url, headers=headers, timeout=10)
            if v_res.status_code == 200:
                v_files = v_res.json().get("files", [])
                if v_files and v_files[0].get("id"):
                    v_id = v_files[0].get("id")
                    if public:
                        try:
                            make_file_public(v_id, access_token=access_token)
                        except Exception:
                            pass
                    return v_id
        except Exception:
            pass

        # KHÔNG trả về True: mọi caller đều kiểm tra isinstance(..., str) để lấy drive_file_id
        # rồi MỚI xóa file local. Trả True khiến local bị xóa nhưng drive_file_id = None
        # -> bản ghi Supabase mất link video và engine repair không thể tìm lại file.
        print(f"\n  [!] Đã upload {file_name} nhưng không tra được Drive file ID. Giữ lại file local để upload lại.")
        return False

    except Exception as e:
        print(f"\n  [!] Lỗi khi tải file {file_name}: {e}")
        return False

# Cache kết quả xác minh "file có thuộc tiktok-record/ không" (file_id -> (kết quả, thời điểm))
_OWNERSHIP_CACHE = {}
_OWNERSHIP_CACHE_LOCK = threading.Lock()
_OWNERSHIP_TTL = 600.0
_MAX_PARENT_HOPS = 8

def is_recorder_owned_file(file_id, access_token=None):
    """
    Xác minh file_id nằm trong thư mục `tiktok-record/` (kể cả file con, cháu...).

    Bảo vệ các endpoint nhận file_id từ client (vd: /api/stream-video-id/{file_id})
    khỏi việc ép quyền `anyone` cho BẤT KỲ file Drive nào cùng refresh token nhìn thấy
    (streamers.json, active_recordings.json, file riêng tư khác...).
    """
    if not file_id or not isinstance(file_id, str) or len(file_id) > 128:
        return False

    now = time.time()
    with _OWNERSHIP_CACHE_LOCK:
        hit = _OWNERSHIP_CACHE.get(file_id)
    if hit and (now - hit[1]) < _OWNERSHIP_TTL:
        return hit[0]

    if not access_token:
        access_token = get_access_token()
    if not access_token:
        return False

    headers = {"Authorization": f"Bearer {access_token}"}
    owned = False
    try:
        root_id = find_folder("tiktok-record", access_token=access_token)
        if not root_id:
            return False

        seen = set()
        cur = file_id
        for _ in range(_MAX_PARENT_HOPS):
            if not cur or cur in seen:
                break
            seen.add(cur)
            if cur == root_id:
                owned = True
                break
            res = None
            try:
                res = requests.get(
                    f"https://www.googleapis.com/drive/v3/files/{cur}",
                    headers=headers,
                    params={"fields": "id,name,parents,trashed"},
                    timeout=10,
                )
                if res.status_code != 200:
                    return False
                meta = res.json() or {}
            except Exception:
                return False
            finally:
                if res is not None:
                    try:
                        res.close()
                    except Exception:
                        pass
            if meta.get("trashed"):
                return False
            parents = meta.get("parents") or []
            if not parents:
                break
            cur = parents[0]
    except Exception as verify_err:
        print(f"  [!] Không xác minh được chủ sở hữu file {file_id}: {verify_err}")
        return False

    with _OWNERSHIP_CACHE_LOCK:
        # Giữ TTL đầy đủ nếu đúng, rút ngắn nếu sai (tránh cache nhầm lâu khi lỗi mạng tạm).
        _OWNERSHIP_CACHE[file_id] = (owned, now if owned else now - _OWNERSHIP_TTL + 30)
        if len(_OWNERSHIP_CACHE) > 512:
            _OWNERSHIP_CACHE.clear()
    return owned

def make_file_public(file_id, access_token=None):
    """Cấp quyền đọc công khai (anyoneWithLink) để tải qua CDN tốc độ cao không cần đăng nhập."""
    try:
        if not access_token:
            access_token = get_access_token()
        if not access_token:
            return False
        headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
        url = f"https://www.googleapis.com/drive/v3/files/{file_id}/permissions"
        res = None
        try:
            res = requests.post(url, headers=headers, json={"role": "reader", "type": "anyone"}, timeout=10)
            status = getattr(res, "status_code", 0)
            body = (getattr(res, "text", "") or "")
            if status in (200, 201):
                return True
            # Google trả 400/403 khi quyền đã tồn tại -> vẫn coi là thành công
            if status in (400, 403) and ("already" in body.lower() or "permission" in body.lower()):
                return True
            print(f"  [!] Không cấp quyền công khai cho {file_id} (HTTP {status}): {body[:200]}")
            return False
        finally:
            if res is not None and hasattr(res, "close"):
                try:
                    res.close()
                except Exception:
                    pass
    except Exception:
        return False

def get_cdn_download_url(file_id):
    """Tạo link CDN tải trực tiếp tốc độ cao tối đa từ máy chủ Edge của Google."""
    return f"https://drive.usercontent.google.com/download?id={file_id}&export=download&authuser=0&confirm=t"

def sync_all_to_gdrive():
    cfg = load_config()
    if not cfg.get("gdrive_refresh_token"):
        print("\n[!] Bạn chưa liên kết tài khoản Google Drive!")
        print("[*] Vui lòng chạy lệnh: python gdrive_auth.py để liên kết 1 lần duy nhất.")
        return

    print("\n" + "=" * 65)
    print("     ĐỒNG BỘ TOÀN BỘ VIDEO LÊN GOOGLE DRIVE: tiktok-record/")
    print("=" * 65)

    token = get_access_token()
    if not token:
        print("[!] Không thể lấy token truy cập Google Drive.")
        return

    print("[1/3] Đang định vị/tạo thư mục gốc: 'tiktok-record' trên Google Drive...")
    root_id = find_or_create_folder("tiktok-record", access_token=token)
    print(f"  [✓] ID thư mục gốc: {root_id}")

    users_set = set()
    try:
        drive_u = load_streamers_from_drive(access_token=token)
        if drive_u and isinstance(drive_u, list):
            users_set.update(drive_u)
    except Exception:
        pass
    cfg = load_config()
    users_set.update(cfg.get("monitored_users", []))
    # ponytail: removed os.listdir scan that added project folders as streamers
    users = list(users_set)
    total_uploaded = 0
    total_files = 0

    for user in users:
        user_folder = os.path.join(BASE_DIR, user)
        if not os.path.exists(user_folder):
            continue

        files = [f for f in os.listdir(user_folder)
                 if f.endswith(".mp4") and not f.endswith(".tmp.mp4")
                 # Không upload phân đoạn phụ: chúng đã nằm trong file ghép hoàn chỉnh
                 and not re.search(r"_seg\d+\.mp4$", f)]
        if not files:
            continue

        print(f"\n[2/3] Đang xử lý thư mục của @{user} ({len(files)} video)...")
        subfolder_id = find_or_create_folder(user, parent_id=root_id, access_token=token)
        print(f"  [✓] Thư mục: tiktok-record/{user}/ (ID: {subfolder_id})")

        for f in files:
            fp = os.path.join(user_folder, f)
            total_files += 1
            ok = upload_file_to_drive(fp, subfolder_id, access_token=token)
            if ok:
                total_uploaded += 1

    print("\n" + "=" * 65)
    print(f"[✓] HOÀN TẤT ĐỒNG BỘ LÊN GOOGLE DRIVE:")
    print(f"    - Đã lưu vào thư mục : tiktok-record/ trên Google Drive của bạn")
    print(f"    - Tổng số video      : {total_uploaded}/{total_files} file đã sẵn sàng")
    print("=" * 65 + "\n")

def load_streamers_from_drive(access_token=None):
    """Đọc danh sách streamer từ file streamers.json trong thư mục tiktok-record trên Google Drive (Thread-Safe)."""
    with _DRIVE_STATUS_LOCK:
        try:
            if not access_token:
                access_token = get_access_token()
            if not access_token:
                return None
            root_id = find_or_create_folder("tiktok-record", access_token=access_token)
            headers = {"Authorization": f"Bearer {access_token}"}
            q = f"name = 'streamers.json' and '{root_id}' in parents and trashed = false"
            url = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q)}&fields=files(id,name)"
            with requests.get(url, headers=headers, timeout=10) as res:
                if res.status_code == 200:
                    files = res.json().get("files", [])
                    if files:
                        file_id = files[0]["id"]
                        down_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
                        with requests.get(down_url, headers=headers, timeout=10) as d_res:
                            if d_res.status_code == 200:
                                data = d_res.json()
                                if isinstance(data, list):
                                    return data
                                if isinstance(data, dict) and "streamers" in data:
                                    return data["streamers"]
        except Exception as e:
            print(f"[!] Lỗi đọc streamers.json từ Drive: {e}")
        return None

def save_streamers_to_drive(streamers_list, access_token=None):
    """Lưu danh sách streamer vào file streamers.json trong thư mục tiktok-record trên Google Drive (Thread-Safe)."""
    with _DRIVE_STATUS_LOCK:
        try:
            if not access_token:
                access_token = get_access_token()
            if not access_token:
                return False
            root_id = find_or_create_folder("tiktok-record", access_token=access_token)
            headers = {"Authorization": f"Bearer {access_token}"}
            q = f"name = 'streamers.json' and '{root_id}' in parents and trashed = false"
            url = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q)}&fields=files(id,name)"
            file_id = None
            with requests.get(url, headers=headers, timeout=10) as res:
                if res.status_code != 200:
                    # Không phân biệt được "chưa có file" với "tra cứu lỗi" -> KHÔNG tạo file mới,
                    # nếu không Drive sẽ có 2 streamers.json và reader lấy nhánh cũ (mất streamer).
                    print(f"[!] Không tra được streamers.json trên Drive (HTTP {res.status_code}). Bỏ qua lần ghi này.")
                    return False
                files = res.json().get("files", [])
                if files:
                    file_id = files[0]["id"]

            content_bytes = json.dumps(streamers_list, indent=2, ensure_ascii=False).encode("utf-8")
            if file_id:
                up_url = f"https://www.googleapis.com/upload/drive/v3/files/{file_id}?uploadType=media"
                with requests.patch(
                    up_url,
                    headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                    data=content_bytes,
                    timeout=15
                ) as up_res:
                    if up_res.status_code == 200:
                        return True
                    if up_res.status_code != 404:
                        return False

            meta = {
                "name": "streamers.json",
                "parents": [root_id]
            }
            files = {
                "data": ("metadata", json.dumps(meta), "application/json; charset=UTF-8"),
                "file": ("streamers.json", content_bytes, "application/json")
            }
            create_url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart"
            with requests.post(create_url, headers={"Authorization": f"Bearer {access_token}"}, files=files, timeout=15) as c_res:
                return c_res.status_code in [200, 201]
        except Exception as e:
            print(f"[!] Lỗi ghi streamers.json lên Drive: {e}")
        return False

def load_active_recordings_from_drive(access_token=None, as_details=False):
    """
    Đọc danh sách các streamer đang được ghi hình thời gian thực từ Google Drive (Thread-Safe).
    Bao gồm trường updated_at để theo dõi TTL.
    Nếu as_details=False: trả về danh sách username [str] để tương thích ngược 100%.
    Nếu as_details=True: trả về danh sách chi tiết [{'username': str, 'updated_at': int}].
    """
    with _DRIVE_STATUS_LOCK:
        try:
            if not access_token:
                access_token = get_access_token()
            if not access_token:
                return []
            root_id = find_or_create_folder("tiktok-record", access_token=access_token)
            headers = {"Authorization": f"Bearer {access_token}"}
            q = f"name = 'active_recordings.json' and '{root_id}' in parents and trashed = false"
            url = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q)}&fields=files(id,name)"
            with requests.get(url, headers=headers, timeout=12) as res:
                if res.status_code == 200:
                    files = res.json().get("files", [])
                    if files:
                        file_id = files[0]["id"]
                        down_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
                        with requests.get(down_url, headers=headers, timeout=12) as d_res:
                            if d_res.status_code == 200:
                                raw_data = d_res.json()
                                if not isinstance(raw_data, list):
                                    return []

                                details = []
                                now_ts = int(time.time())
                                for item in raw_data:
                                    if isinstance(item, dict) and "username" in item:
                                        details.append({
                                            "username": str(item["username"]).strip().replace("@", "").lower(),
                                            "updated_at": item.get("updated_at", now_ts)
                                        })
                                    elif isinstance(item, str) and item.strip():
                                        details.append({
                                            "username": item.strip().replace("@", "").lower(),
                                            "updated_at": now_ts
                                        })

                                if as_details:
                                    return details
                                return [d["username"] for d in details]
        except Exception as e:
            print(f"[!] Lỗi đọc active_recordings.json từ Drive: {e}")
        return []

def set_users_recording_status_drive(users: list, is_recording: bool = True, access_token=None):
    """
    Cập nhật trạng thái đang quay của danh sách streamer lên Google Drive trong 1 request (Thread-Safe).
    Tự động lưu kèm trường updated_at (epoch timestamp) để theo dõi TTL.
    """
    if not users:
        return True
    global _LAST_HEARTBEAT_TS, _LAST_HEARTBEAT_KEY
    clean_users = tuple(sorted({str(u).strip().replace("@", "").lower() for u in users if str(u).strip()}))
    hb_key = (clean_users, bool(is_recording))
    with _DRIVE_STATUS_LOCK:
        # Bỏ qua heartbeat "đang ghi" trùng lặp trong khoảng _HEARTBEAT_MIN_INTERVAL.
        # Không throttle is_recording=False (cần gỡ trạng thái ngay) để API không hiển thị sai.
        if (
            is_recording
            and clean_users
            and _LAST_HEARTBEAT_KEY == hb_key
            and (time.monotonic() - _LAST_HEARTBEAT_TS) < _HEARTBEAT_MIN_INTERVAL
        ):
            return True
        try:
            if not access_token:
                access_token = get_access_token()
            if not access_token:
                return False
            root_id = find_or_create_folder("tiktok-record", access_token=access_token)
            headers = {"Authorization": f"Bearer {access_token}"}
            
            q = f"name = 'active_recordings.json' and '{root_id}' in parents and trashed = false"
            url = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q)}&fields=files(id,name)"
            file_id = None
            current_raw = []
            read_failed = False

            # Đọc danh sách đang ghi hiện tại trên Drive (hỗ trợ thử lại 1 lần nếu mạng trễ)
            for attempt in range(2):
                try:
                    with requests.get(url, headers=headers, timeout=12) as res:
                        if res.status_code != 200:
                            if attempt == 1:
                                print(f"\n[!] Không tra được active_recordings.json trên Drive (HTTP {res.status_code}). KHÔNG ghi để tránh mất dữ liệu streamer khác.")
                                return False
                            time.sleep(1)
                            continue
                        files = res.json().get("files", [])
                        if files:
                            file_id = files[0]["id"]
                            with requests.get(f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media", headers=headers, timeout=12) as d_res:
                                if d_res.status_code == 200:
                                    current_raw = d_res.json()
                                    if not isinstance(current_raw, list):
                                        read_failed = True
                                    else:
                                        read_failed = False
                                else:
                                    read_failed = True
                        else:
                            file_id = None
                            current_raw = []
                            read_failed = False
                    if not read_failed:
                        break
                except Exception as read_err:
                    read_failed = True
                    if attempt < 1:
                        time.sleep(1)
                    else:
                        print(f"\n[!] Không đọc được nội dung active_recordings.json ({read_err}).")

            if read_failed:
                print("\n[!] Đọc active_recordings.json thất bại. Bỏ qua lần cập nhật này để không xóa heartbeat của streamer khác.")
                return False

            now_ts = int(time.time())

            normalized_active = []
            for it in current_raw:
                if isinstance(it, dict) and "username" in it:
                    normalized_active.append({
                        "username": str(it["username"]).strip().replace("@", "").lower(),
                        "updated_at": it.get("updated_at", now_ts)
                    })
                elif isinstance(it, str) and it.strip():
                    normalized_active.append({
                        "username": it.strip().replace("@", "").lower(),
                        "updated_at": now_ts
                    })

            clean_users = [str(u).strip().replace("@", "").lower() for u in users if str(u).strip()]
            if is_recording:
                for u in clean_users:
                    found = False
                    for entry in normalized_active:
                        if entry["username"] == u:
                            entry["updated_at"] = now_ts
                            found = True
                            break
                    if not found:
                        normalized_active.append({"username": u, "updated_at": now_ts})
            else:
                users_set = set(clean_users)
                normalized_active = [it for it in normalized_active if it["username"] not in users_set]

            content_bytes = json.dumps(normalized_active, indent=2, ensure_ascii=False).encode("utf-8")
            if file_id:
                up_url = f"https://www.googleapis.com/upload/drive/v3/files/{file_id}?uploadType=media"
                with requests.patch(up_url, headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}, data=content_bytes, timeout=10) as patch_res:
                    if patch_res.status_code == 200:
                        _LAST_HEARTBEAT_TS = time.monotonic()
                        _LAST_HEARTBEAT_KEY = hb_key
                        return True
                    if patch_res.status_code != 404:
                        return False

            meta = {"name": "active_recordings.json", "parents": [root_id]}
            files_data = {
                "data": ("metadata", json.dumps(meta), "application/json; charset=UTF-8"),
                "file": ("active_recordings.json", content_bytes, "application/json")
            }
            create_url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart"
            with requests.post(create_url, headers={"Authorization": f"Bearer {access_token}"}, files=files_data, timeout=10) as post_res:
                if post_res.status_code in [200, 201]:
                    _LAST_HEARTBEAT_TS = time.monotonic()
                    _LAST_HEARTBEAT_KEY = hb_key
                    return True
                return False
        except Exception as e:
            print(f"[!] Lỗi cập nhật active_recordings lên Drive: {e}")
            return False

def set_user_recording_status_drive(user: str, is_recording: bool, access_token=None):
    """
    Cập nhật trạng thái đang quay của một streamer lên Google Drive (Thread-Safe).
    Tự động lưu kèm trường updated_at (epoch timestamp) để theo dõi TTL.
    """
    return set_users_recording_status_drive([user], is_recording=is_recording, access_token=access_token)

def create_streamer_folder_drive(user: str, access_token=None):
    """
    Tạo thư mục tiktok-record/<user> trên Google Drive ngay khi thêm streamer.
    Trả về (True, folder_id) hoặc (False, error_msg).
    """
    try:
        if not access_token:
            access_token = get_access_token()
        if not access_token:
            return False, "Chưa có Access Token Google Drive (Vui lòng kiểm tra biến môi trường GDRIVE_REFRESH_TOKEN)"
        
        user = user.strip().replace("@", "").lower()
        root_id = find_or_create_folder("tiktok-record", access_token=access_token)
        subfolder_id = find_or_create_folder(user, parent_id=root_id, access_token=access_token)
        return True, subfolder_id
    except Exception as e:
        return False, str(e)

def delete_streamer_folder_drive(user: str, access_token=None):
    """
    Xóa vĩnh viễn toàn bộ thư mục tiktok-record/<user> cùng toàn bộ video bên trong trên Google Drive.
    Trả về (True, message) hoặc (False, error_msg).
    """
    try:
        if not access_token:
            access_token = get_access_token()
        if not access_token:
            return False, "Chưa có Access Token Google Drive (Vui lòng kiểm tra biến môi trường GDRIVE_REFRESH_TOKEN)"
        
        user = user.strip().replace("@", "").lower()
        root_id = find_or_create_folder("tiktok-record", access_token=access_token)
        headers = {"Authorization": f"Bearer {access_token}"}
        
        deleted_folders = 0
        deleted_files = 0
        
        # 1. Tìm và xóa vĩnh viễn tất cả thư mục mang tên user bên trong tiktok-record
        safe_user = user.replace("'", "\\'")
        q = f"name = '{safe_user}' and mimeType = 'application/vnd.google-apps.folder' and '{root_id}' in parents and trashed = false"
        url = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q)}&fields=files(id,name)"
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code != 200:
            # Lookup lỗi (401/429/5xx) KHÔNG được trả lời "Không tìm thấy thư mục":
            # caller sẽ xóa local + bản ghi Supabase trong khi video vẫn còn trên Drive.
            return False, f"Tra cứu thư mục @{user} trên Drive thất bại (HTTP {res.status_code}). KHÔNG xóa dữ liệu để tránh mất link video."
        folders = res.json().get("files", [])
        for folder in folders:
            folder_id = folder["id"]
            del_url = f"https://www.googleapis.com/drive/v3/files/{folder_id}"
            del_res = requests.delete(del_url, headers=headers, timeout=15)
            if del_res.status_code in [200, 204]:
                deleted_folders += 1

        # 2. Xóa các file video/thumbnail độc lập thuộc về user còn sót lại trực tiếp dưới root tiktok-record
        try:
            q_files = f"'{root_id}' in parents and (name starts with '{safe_user}_' or name starts with '{safe_user}.') and trashed = false"
            url_files = f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(q_files)}&fields=files(id,name)"
            res_files = requests.get(url_files, headers=headers, timeout=10)
            if res_files.status_code == 200:
                stray_files = res_files.json().get("files", [])
                for f in stray_files:
                    f_del = requests.delete(f"https://www.googleapis.com/drive/v3/files/{f['id']}", headers=headers, timeout=10)
                    if f_del.status_code in [200, 204]:
                        deleted_files += 1
        except Exception:
            pass

        # 3. Xóa thư mục staging tạm nếu có (tiktok-record/_staging/<user>)
        try:
            staging_root_q = f"name = '_staging' and mimeType = 'application/vnd.google-apps.folder' and '{root_id}' in parents and trashed = false"
            s_res = requests.get(f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(staging_root_q)}&fields=files(id)", headers=headers, timeout=10)
            if s_res.status_code == 200:
                s_files = s_res.json().get("files", [])
                if s_files:
                    s_root_id = s_files[0]["id"]
                    u_stag_q = f"name = '{safe_user}' and mimeType = 'application/vnd.google-apps.folder' and '{s_root_id}' in parents and trashed = false"
                    u_s_res = requests.get(f"https://www.googleapis.com/drive/v3/files?q={requests.utils.quote(u_stag_q)}&fields=files(id)", headers=headers, timeout=10)
                    if u_s_res.status_code == 200:
                        for sf in u_s_res.json().get("files", []):
                            requests.delete(f"https://www.googleapis.com/drive/v3/files/{sf['id']}", headers=headers, timeout=15)
                            deleted_folders += 1
        except Exception:
            pass

        # Xóa cache thư mục để tránh trả về folder_id cũ đã bị xóa
        try:
            with _FOLDER_CACHE_LOCK:
                _FOLDER_CACHE.pop((user, root_id), None)
                _FOLDER_CACHE.pop((user, None), None)
                _FOLDER_CACHE.pop(("_staging", root_id), None)
                for k in list(_FOLDER_CACHE.keys()):
                    if k[0] == user:
                        _FOLDER_CACHE.pop(k, None)
        except Exception:
            pass

        if deleted_folders > 0 or deleted_files > 0:
            return True, f"Đã xóa vĩnh viễn {deleted_folders} thư mục và {deleted_files} file của @{user} trên Google Drive"
        else:
            return True, f"Không tìm thấy thư mục 'tiktok-record/{user}/' trên Google Drive"
    except Exception as e:
        return False, str(e)

def download_file_from_drive(file_id, dest_path, access_token=None):
    """Tải một file từ Google Drive về đường dẫn cục bộ (retry lỗi mạng/5xx, refresh token 1 lần nếu 401, dừng ngay nếu 404)."""
    if not access_token:
        access_token = get_access_token()
    if not access_token:
        return False
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
    tmp_dest = dest_path + ".tmp"
    refreshed = False
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    attempt = 0
    while attempt < 3:
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            with requests.get(url, headers=headers, stream=True, timeout=(15, 120)) as r:
                if r.status_code == 404:
                    print(f"[!] File {file_id} không tồn tại trên Drive (HTTP 404).")
                    return False
                if r.status_code == 401 and not refreshed:
                    refreshed = True
                    new_token = get_access_token(force_refresh=True)
                    if new_token:
                        access_token = new_token
                        continue
                r.raise_for_status()
                with open(tmp_dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
            if os.path.exists(tmp_dest) and os.path.getsize(tmp_dest) > 0:
                os.replace(tmp_dest, dest_path)
                return True
            return False
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            print(f"[!] Lỗi tải file {file_id} từ Drive (lần {attempt+1}/3, HTTP {status}): {e}")
            if os.path.exists(tmp_dest):
                try:
                    os.remove(tmp_dest)
                except Exception:
                    pass
            if status is not None and 400 <= status < 500 and status not in (408, 429):
                return False
        except Exception as e:
            print(f"[!] Lỗi tải file {file_id} từ Drive (lần {attempt+1}/3): {e}")
            if os.path.exists(tmp_dest):
                try:
                    os.remove(tmp_dest)
                except Exception:
                    pass
        attempt += 1
        if attempt < 3:
            time.sleep(2.0 * attempt)
    return False

def delete_file_drive(file_id, access_token=None):
    """Xóa một file hoặc thư mục đơn lẻ trên Google Drive."""
    evict_folder_cache(folder_id=file_id)
    if not access_token:
        access_token = get_access_token()
    if not access_token:
        return False
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        with requests.delete(f"https://www.googleapis.com/drive/v3/files/{file_id}", headers=headers, timeout=15) as del_res:
            return del_res.status_code in [200, 204]
    except Exception as e:
        print(f"[!] Lỗi xóa file {file_id} trên Drive: {e}")
        return False

def clean_corrupt_files_from_drive(access_token=None, min_size_bytes=250000):
    """
    Quét toàn bộ thư mục 'tiktok-record' trên Google Drive và xóa triệt để
    các file video .mp4 bị lỗi 0:00s hoặc dung lượng rác (< 250 KB) cùng thumbnail rác tương ứng.
    """
    if not access_token:
        access_token = get_access_token()
    if not access_token:
        print("[!] Không có access token Google Drive.")
        return 0

    root_id = find_or_create_folder("tiktok-record", access_token=access_token)
    headers = {"Authorization": f"Bearer {access_token}"}
    
    # 1. Tìm tất cả các subfolder streamer
    q_folders = f"'{root_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    folders = []
    with requests.get("https://www.googleapis.com/drive/v3/files", headers=headers, params={"q": q_folders, "fields": "files(id,name)", "pageSize": 1000}, timeout=15) as res_f:
        if res_f.status_code == 200:
            folders = res_f.json().get("files", [])
    
    total_deleted = 0
    for fold in folders:
        f_id = fold["id"]
        f_name = fold["name"]
        q_files = f"'{f_id}' in parents and trashed = false"
        files = []
        with requests.get("https://www.googleapis.com/drive/v3/files", headers=headers, params={"q": q_files, "fields": "files(id,name,mimeType,size)", "pageSize": 1000}, timeout=15) as res_files:
            if res_files.status_code == 200:
                files = res_files.json().get("files", [])
        
        # Tạo map tên thumbnail -> id
        thumbs = {f["name"]: f["id"] for f in files if f["name"].endswith(".jpg")}
        
        for f in files:
            fname = f["name"]
            fid = f["id"]
            if fname.endswith(".mp4"):
                sz = int(f.get("size", 0))
                if sz < min_size_bytes:
                    print(f"  🗑️ [Drive Cleaner] Phát hiện video rác lỗi 0:00s ({sz} bytes): {f_name}/{fname}")
                    try:
                        # Xóa file video trên Drive
                        with requests.delete(f"https://www.googleapis.com/drive/v3/files/{fid}", headers=headers, timeout=15) as del_mp4:
                            pass
                        total_deleted += 1
                        time.sleep(0.15)
                        
                        # Xóa thumbnail tương ứng nếu có
                        base = fname.replace(".mp4", "")
                        thumb_name = base + ".jpg"
                        if thumb_name in thumbs:
                            with requests.delete(f"https://www.googleapis.com/drive/v3/files/{thumbs[thumb_name]}", headers=headers, timeout=15) as del_thumb:
                                pass
                            print(f"  🗑️ [Drive Cleaner] Đã dọn kèm thumbnail: {thumb_name}")
                            time.sleep(0.1)
                    except Exception as del_err:
                        print(f"  [!] Bỏ qua file do lỗi timeout Drive: {del_err}")

    print(f"[✓] Đã dọn dẹp sạch sẽ {total_deleted} file video lỗi/rác trên Google Drive!")
    return total_deleted


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Google Drive Sync Manager")
    parser.add_argument("--upload-all", action="store_true", help="Đồng bộ toàn bộ video lên Google Drive")
    parser.add_argument("--file", help="Đường dẫn file video cần upload")
    parser.add_argument("--user", help="Tên user tương ứng")
    args = parser.parse_args()

    if args.upload_all:
        sync_all_to_gdrive()
    elif args.file and args.user:
        token = get_access_token()
        root_id = find_or_create_folder("tiktok-record", access_token=token)
        sub_id = find_or_create_folder(args.user, parent_id=root_id, access_token=token)
        upload_file_to_drive(args.file, sub_id, access_token=token)
    else:
        sync_all_to_gdrive()
