import os
import re
import hmac
import json
import base64
import hashlib
import mimetypes
from io import BytesIO
from pathlib import Path
from datetime import datetime
from uuid import uuid4
from urllib.parse import quote

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components


# -----------------------------
# App settings
# -----------------------------
st.set_page_config(
    page_title="File Upload Manager",
    page_icon="📁",
    layout="wide",
)


# -----------------------------
# Basic helpers
# -----------------------------
def safe_filename(filename: str) -> str:
    """
    Keep only safe characters from uploaded filename.
    This prevents path traversal and messy file names.
    """
    filename = Path(filename).name
    filename = re.sub(r"[^A-Za-z0-9._ -]", "_", filename).strip()
    return filename or "uploaded_file"


def get_setting(key: str, default: str = "") -> str:
    """
    Read setting from Streamlit secrets first, then environment variables.
    """
    try:
        value = st.secrets.get(key, os.getenv(key, default))
    except Exception:
        value = os.getenv(key, default)
    return str(value).strip()


def format_size(size_bytes: int) -> str:
    size = float(size_bytes or 0)
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def check_login(username: str, password: str) -> bool:
    return hmac.compare_digest(username, ADMIN_USERNAME) and hmac.compare_digest(
        password, ADMIN_PASSWORD
    )


def guess_mime_type(file_name: str, fallback: str = "application/octet-stream") -> str:
    guessed_type, _ = mimetypes.guess_type(file_name)
    return guessed_type or fallback


def decode_text(file_bytes: bytes) -> str:
    """
    Try common encodings so text-like files can be read.
    """
    for encoding in ["utf-8", "utf-8-sig", "cp1252", "latin-1"]:
        try:
            return file_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return file_bytes.decode("utf-8", errors="replace")


def backendless_quote_path(path: str) -> str:
    """
    URL-encode each path segment while keeping / between folders.
    """
    parts = [part for part in str(path).strip("/").split("/") if part]
    return "/".join(quote(part, safe="") for part in parts)


# -----------------------------
# Credentials / Backendless settings
# -----------------------------
ADMIN_USERNAME = get_setting("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = get_setting("ADMIN_PASSWORD", "admin123")

# Recommended: use your Backendless subdomain from Manage > App Settings.
# Example value format: your-app.backendless.app
BACKENDLESS_SUBDOMAIN = get_setting("BACKENDLESS_SUBDOMAIN", "")

# Optional legacy format. Use these only if you do not use BACKENDLESS_SUBDOMAIN.
BACKENDLESS_API_URL = get_setting("BACKENDLESS_API_URL", "https://api.backendless.com")
BACKENDLESS_APP_ID = get_setting("BACKENDLESS_APP_ID", "")
BACKENDLESS_REST_API_KEY = get_setting("BACKENDLESS_REST_API_KEY", "")

BACKENDLESS_TABLE = get_setting("BACKENDLESS_TABLE", "uploads")
BACKENDLESS_FOLDER = get_setting("BACKENDLESS_FOLDER", "uploaded_files")


# -----------------------------
# Backendless API helpers
# -----------------------------
def backendless_configured() -> bool:
    return bool(BACKENDLESS_SUBDOMAIN) or bool(
        BACKENDLESS_APP_ID and BACKENDLESS_REST_API_KEY
    )


def backendless_base_url() -> str:
    """
    Supports both Backendless subdomain API and legacy api.backendless.com format.
    """
    if BACKENDLESS_SUBDOMAIN:
        domain = BACKENDLESS_SUBDOMAIN.strip().replace("https://", "").replace("http://", "")
        return f"https://{domain.rstrip('/')}/api"

    if BACKENDLESS_APP_ID and BACKENDLESS_REST_API_KEY:
        api = BACKENDLESS_API_URL.rstrip("/")
        return f"{api}/{BACKENDLESS_APP_ID}/{BACKENDLESS_REST_API_KEY}"

    raise RuntimeError("Backendless is not configured.")


def backendless_url(path: str) -> str:
    return f"{backendless_base_url().rstrip('/')}/{path.lstrip('/')}"


def parse_backendless_error(response: requests.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            message = payload.get("message") or payload.get("error") or payload.get("code")
            if message:
                return str(message)
            return json.dumps(payload)
    except Exception:
        pass
    return response.text or f"HTTP {response.status_code}"


def request_backendless(method: str, path: str, **kwargs):
    url = backendless_url(path)
    try:
        response = requests.request(method, url, timeout=kwargs.pop("timeout", 60), **kwargs)
    except requests.RequestException as exc:
        raise RuntimeError(f"Backendless request failed: {exc}") from exc

    if response.status_code >= 400:
        raise RuntimeError(parse_backendless_error(response))

    if not response.content:
        return None

    try:
        return response.json()
    except ValueError:
        return response.text


def create_file_record(record: dict) -> dict:
    return request_backendless(
        "POST",
        f"data/{BACKENDLESS_TABLE}",
        headers={"Content-Type": "application/json"},
        json=record,
    )


def list_files() -> list[dict]:
    """
    Load records from the Backendless data table.
    Uses paging so it can show more than 100 records.
    """
    rows: list[dict] = []
    page_size = 100
    offset = 0

    while True:
        data = request_backendless(
            "GET",
            f"data/{BACKENDLESS_TABLE}",
            params={
                "pageSize": page_size,
                "offset": offset,
                "sortBy": "uploadedAt desc",
            },
        )

        if not data:
            break

        if not isinstance(data, list):
            raise RuntimeError("Unexpected Backendless data response.")

        rows.extend(data)

        if len(data) < page_size:
            break
        offset += page_size

    rows.sort(key=lambda item: str(item.get("uploadedAt", "")), reverse=True)
    return rows


def file_already_uploaded(original_name: str, file_size: int, content_hash: str) -> bool:
    """
    Prevent duplicate upload on Streamlit reruns.
    """
    try:
        rows = list_files()
    except Exception:
        return False

    for row in rows:
        if (
            str(row.get("originalName", "")) == original_name
            and int(row.get("fileSize", 0) or 0) == int(file_size)
            and str(row.get("contentHash", "")) == content_hash
        ):
            return True
    return False


def upload_backendless_file(stored_name: str, file_bytes: bytes, mime_type: str) -> dict:
    remote_path = f"{BACKENDLESS_FOLDER.strip('/')}/{stored_name}"
    encoded_remote_path = backendless_quote_path(remote_path)

    # Backendless expects multipart/form-data. requests creates the header automatically.
    files = {
        "upload": (stored_name, file_bytes, mime_type or "application/octet-stream")
    }
    return request_backendless(
        "POST",
        f"files/{encoded_remote_path}?overwrite=true",
        files=files,
        timeout=180,
    )


def delete_backendless_file(file_path: str) -> None:
    if not file_path:
        return
    encoded_path = backendless_quote_path(file_path)
    request_backendless("DELETE", f"files/{encoded_path}")


def delete_file_record(object_id: str) -> None:
    request_backendless("DELETE", f"data/{BACKENDLESS_TABLE}/{quote(object_id, safe='')}")


def delete_file(row: dict) -> bool:
    object_id = str(row.get("objectId", ""))
    if not object_id:
        raise RuntimeError("This record does not have an objectId.")

    file_path = str(row.get("filePath", ""))

    # Delete from File Service first. If file is already missing, still remove the DB record.
    try:
        delete_backendless_file(file_path)
    except Exception:
        pass

    delete_file_record(object_id)
    return True


def download_backendless_file(row: dict) -> bytes:
    file_url = str(row.get("fileURL", ""))
    file_path = str(row.get("filePath", ""))

    if file_url:
        url = file_url
    elif file_path:
        url = backendless_url(f"files/{backendless_quote_path(file_path)}")
    else:
        raise RuntimeError("No file URL/path found for this record.")

    try:
        response = requests.get(url, timeout=120)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not download file: {exc}") from exc

    if response.status_code >= 400:
        raise RuntimeError(parse_backendless_error(response))

    return response.content


# -----------------------------
# File preview / read helpers
# -----------------------------
def preview_text(file_bytes: bytes, language: str = "") -> None:
    text = decode_text(file_bytes)
    if len(text) > 200_000:
        st.warning("This file is large. Showing the first 200,000 characters.")
        text = text[:200_000]
    st.code(text, language=language)


def preview_pdf(file_name: str, file_bytes: bytes) -> None:
    st.subheader("PDF Preview")

    pdf_base64 = base64.b64encode(file_bytes).decode("utf-8")
    components.html(
        f"""
        <iframe
            src="data:application/pdf;base64,{pdf_base64}"
            width="100%"
            height="700"
            type="application/pdf">
        </iframe>
        """,
        height=720,
    )

    with st.expander("Extracted PDF text"):
        try:
            from pypdf import PdfReader

            reader = PdfReader(BytesIO(file_bytes))
            pages_text = []
            for i, page in enumerate(reader.pages, start=1):
                page_text = page.extract_text() or ""
                pages_text.append(f"\n--- Page {i} ---\n{page_text}")

            extracted_text = "\n".join(pages_text).strip()
            if extracted_text:
                st.text_area(
                    "PDF text",
                    extracted_text[:300_000],
                    height=400,
                )
            else:
                st.info("No selectable text found. This PDF may be scanned/image-based.")
        except Exception as exc:
            st.warning(f"Could not extract PDF text: {exc}")


def preview_excel(file_bytes: bytes) -> None:
    try:
        excel_file = pd.ExcelFile(BytesIO(file_bytes))
        sheet_names = excel_file.sheet_names

        if not sheet_names:
            st.info("No sheets found.")
            return

        selected_sheet = st.selectbox("Select sheet", sheet_names)
        df = pd.read_excel(BytesIO(file_bytes), sheet_name=selected_sheet)

        st.write(f"Rows: **{len(df)}**, Columns: **{len(df.columns)}**")
        st.dataframe(df, use_container_width=True)
    except Exception as exc:
        st.error(f"Could not read Excel file: {exc}")


def preview_csv(file_bytes: bytes) -> None:
    try:
        df = pd.read_csv(BytesIO(file_bytes))
        st.write(f"Rows: **{len(df)}**, Columns: **{len(df.columns)}**")
        st.dataframe(df, use_container_width=True)
    except Exception:
        st.warning("Could not read as CSV table. Showing as text instead.")
        preview_text(file_bytes)


def preview_json(file_bytes: bytes) -> None:
    try:
        text = decode_text(file_bytes)
        st.json(json.loads(text))
    except Exception:
        st.warning("Could not read as JSON. Showing as text instead.")
        preview_text(file_bytes, language="json")


def preview_zip(file_bytes: bytes) -> None:
    try:
        import zipfile

        with zipfile.ZipFile(BytesIO(file_bytes)) as zf:
            rows = []
            for info in zf.infolist():
                rows.append(
                    {
                        "Name": info.filename,
                        "Size": format_size(info.file_size),
                        "Compressed": format_size(info.compress_size),
                    }
                )
            st.dataframe(rows, use_container_width=True, hide_index=True)
    except Exception as exc:
        st.error(f"Could not read ZIP file: {exc}")


def preview_unknown(file_bytes: bytes) -> None:
    st.info(
        "Preview is not available for this file type. "
        "You can still download it. Showing a small binary/hex preview below."
    )

    sample = file_bytes[:1024]
    hex_preview = " ".join(f"{b:02x}" for b in sample)
    st.code(hex_preview)


def render_file_preview(file_name: str, file_bytes: bytes, mime_type: str | None = None) -> None:
    mime_type = mime_type or guess_mime_type(file_name)
    ext = Path(file_name).suffix.lower()

    st.subheader("View")
    st.caption(f"File: {file_name} | Type: {mime_type} | Size: {format_size(len(file_bytes))}")

    image_exts = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg"}
    audio_exts = {".mp3", ".wav", ".ogg", ".m4a", ".aac", ".flac"}
    video_exts = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
    text_exts = {
        ".txt", ".log", ".md", ".csv", ".tsv", ".json", ".xml", ".html", ".htm",
        ".css", ".js", ".jsx", ".ts", ".tsx", ".py", ".java", ".c", ".cpp",
        ".cs", ".php", ".rb", ".go", ".rs", ".sql", ".yaml", ".yml", ".toml",
        ".ini", ".bat", ".ps1", ".sh",
    }

    try:
        if ext in image_exts or mime_type.startswith("image/"):
            st.image(file_bytes, use_container_width=True)

        elif ext in audio_exts or mime_type.startswith("audio/"):
            st.audio(file_bytes)

        elif ext in video_exts or mime_type.startswith("video/"):
            st.video(file_bytes)

        elif ext == ".pdf" or mime_type == "application/pdf":
            preview_pdf(file_name, file_bytes)

        elif ext in {".xlsx", ".xlsm", ".xls"}:
            preview_excel(file_bytes)

        elif ext == ".csv":
            preview_csv(file_bytes)

        elif ext == ".tsv":
            try:
                df = pd.read_csv(BytesIO(file_bytes), sep="\t")
                st.dataframe(df, use_container_width=True)
            except Exception:
                preview_text(file_bytes)

        elif ext == ".json" or mime_type == "application/json":
            preview_json(file_bytes)

        elif ext == ".zip":
            preview_zip(file_bytes)

        elif ext in text_exts or mime_type.startswith("text/"):
            language = ext.replace(".", "")
            preview_text(file_bytes, language=language)

        else:
            preview_unknown(file_bytes)

    except Exception as exc:
        st.error(f"Could not preview this file: {exc}")
        preview_unknown(file_bytes)


# -----------------------------
# Pages
# -----------------------------
def show_backendless_setup_help() -> None:
    st.error("Backendless connection is not configured.")
    st.write("Create this file in your Streamlit project: `.streamlit/secrets.toml`")
    st.code(
        '''ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "admin123"

# Recommended: paste your Backendless subdomain from App Settings
BACKENDLESS_SUBDOMAIN = "your-subdomain.backendless.app"

# Optional names
BACKENDLESS_TABLE = "uploads"
BACKENDLESS_FOLDER = "uploaded_files"

# Optional legacy method instead of BACKENDLESS_SUBDOMAIN:
# BACKENDLESS_API_URL = "https://api.backendless.com"
# BACKENDLESS_APP_ID = "your-application-id"
# BACKENDLESS_REST_API_KEY = "your-rest-api-key"
''',
        language="toml",
    )
    st.warning("After saving secrets.toml, stop Streamlit and run it again.")


def upload_page() -> None:
    if not backendless_configured():
        show_backendless_setup_help()
        return

    # This key changes after upload so the file_uploader clears automatically.
    if "upload_input_key" not in st.session_state:
        st.session_state.upload_input_key = 0

    # Show upload result as a temporary toast, not a fixed success box.
    upload_message = st.session_state.pop("upload_message", None)
    upload_icon = st.session_state.pop("upload_icon", "✅")
    if upload_message:
        st.toast(upload_message, icon=upload_icon)

    uploaded_files = st.file_uploader(
        " ",
        accept_multiple_files=True,
        type=None,
        key=f"upload_files_{st.session_state.upload_input_key}",
    )

    if not uploaded_files:
        return

    saved_count = 0
    skipped_count = 0
    error_messages = []

    for uploaded_file in uploaded_files:
        try:
            original_name = safe_filename(uploaded_file.name)
            file_bytes = uploaded_file.getvalue()
            file_size = len(file_bytes)
            content_hash = hashlib.sha256(file_bytes).hexdigest()

            # Prevent duplicate auto-upload on Streamlit reruns.
            if file_already_uploaded(original_name, file_size, content_hash):
                skipped_count += 1
                continue

            file_id = str(uuid4())
            stored_name = f"{file_id}_{original_name}"
            mime_type = uploaded_file.type or guess_mime_type(original_name)

            uploaded_result = upload_backendless_file(
                stored_name=stored_name,
                file_bytes=file_bytes,
                mime_type=mime_type,
            )

            file_url = ""
            if isinstance(uploaded_result, dict):
                file_url = str(uploaded_result.get("fileURL", ""))

            record = {
                "fileId": file_id,
                "originalName": original_name,
                "storedName": stored_name,
                "fileType": mime_type,
                "fileSize": file_size,
                "contentHash": content_hash,
                "uploadedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "fileURL": file_url,
                "filePath": f"{BACKENDLESS_FOLDER.strip('/')}/{stored_name}",
                "extension": Path(original_name).suffix.lower(),
            }
            create_file_record(record)
            saved_count += 1

        except Exception as exc:
            error_messages.append(f"{uploaded_file.name}: {exc}")

    messages = []
    if saved_count:
        messages.append(f"{saved_count} uploaded")
    if skipped_count:
        messages.append(f"{skipped_count} already uploaded, skipped")

    if messages:
        st.session_state.upload_message = " | ".join(messages)
        st.session_state.upload_icon = "✅" if saved_count else "ℹ️"
        st.session_state.upload_input_key += 1
        st.rerun()

    for message in error_messages:
        st.error(message)


def admin_login() -> bool:
    if "admin_logged_in" not in st.session_state:
        st.session_state.admin_logged_in = False

    if st.session_state.admin_logged_in:
        return True

    with st.form("admin_login_form"):
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        login_clicked = st.form_submit_button("Login", type="primary")

    if login_clicked:
        if check_login(username, password):
            st.session_state.admin_logged_in = True
            st.success("Login successful.")
            st.rerun()
        else:
            st.error("Invalid username or password.")

    return False


def admin_page() -> None:
    if not backendless_configured():
        show_backendless_setup_help()
        return

    if not admin_login():
        return

    st.title("Admin")

    col_a, col_b = st.columns([1, 5])
    with col_a:
        if st.button("Logout"):
            st.session_state.admin_logged_in = False
            st.rerun()

    try:
        files = list_files()
    except Exception as exc:
        st.error(f"Could not load files from Backendless: {exc}")
        return

    if not files:
        st.info("No files uploaded yet.")
        return

    st.divider()

    for f in files:
        original_name = str(f.get("originalName", "uploaded_file"))
        file_size = int(f.get("fileSize", 0) or 0)
        file_type = str(f.get("fileType", "application/octet-stream"))
        uploaded_at = str(f.get("uploadedAt", f.get("created", "")))
        object_id = str(f.get("objectId", f.get("fileId", uuid4())))

        with st.expander(f"{original_name} — {format_size(file_size)}"):
            st.write(f"**File type:** {file_type}")
            st.write(f"**Uploaded at:** {uploaded_at}")

            file_bytes = None
            download_error = None

            try:
                file_bytes = download_backendless_file(f)
            except Exception as exc:
                download_error = str(exc)
                st.error(f"Could not read file from Backendless: {download_error}")

            col1, col2, col3 = st.columns([1, 1, 3])

            with col1:
                if file_bytes is not None:
                    st.download_button(
                        label="Download",
                        data=file_bytes,
                        file_name=original_name,
                        mime=file_type or "application/octet-stream",
                        key=f"download_{object_id}",
                    )
                else:
                    st.button("Download", disabled=True, key=f"download_disabled_{object_id}")

            with col2:
                confirm_delete = st.checkbox(
                    "Confirm delete",
                    key=f"confirm_{object_id}",
                )
                if st.button(
                    "Delete",
                    disabled=not confirm_delete,
                    key=f"delete_{object_id}",
                ):
                    try:
                        if delete_file(f):
                            st.success("File deleted.")
                            st.rerun()
                    except Exception as exc:
                        st.error(f"Could not delete file: {exc}")

            st.divider()

            if file_bytes is not None:
                show_preview = st.toggle(
                    "Show file preview / read file",
                    key=f"preview_{object_id}",
                )
                if show_preview:
                    render_file_preview(
                        file_name=original_name,
                        file_bytes=file_bytes,
                        mime_type=file_type or guess_mime_type(original_name),
                    )


def main() -> None:
    # Button/list-style navigation instead of radio/selectbox.
    if "page" not in st.session_state:
        st.session_state.page = "User"

    if st.sidebar.button("User", use_container_width=True):
        st.session_state.page = "User"

    if st.sidebar.button("Admin", use_container_width=True):
        st.session_state.page = "Admin"

    if st.session_state.page == "User":
        upload_page()
    else:
        admin_page()


if __name__ == "__main__":
    main()
