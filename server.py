"""HTTP REST API and static file server for Smart Campus & Lab Resource Issue Tracker."""

from __future__ import annotations

import base64
import json
import mimetypes
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from ai_engine import CampusAIEngine, cosine_similarity
from db import (
    BASE_DIR,
    CAMPUS_CAMERAS,
    DEFAULT_DB_PATH,
    PRIORITY_MAX_HOURS,
    UPLOAD_DIR,
    VALID_CATEGORIES,
    VALID_PRIORITIES,
    compute_sla_info,
    get_connection,
    init_db,
    iso_now,
    next_ticket_id,
    utc_now,
    verify_password,
)

STATIC_DIR = BASE_DIR / "static"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/gif"}

AI_ENGINE = CampusAIEngine()


class APIError(Exception):
    def __init__(self, status: int, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details or {}


def detect_image_mime(data: bytes) -> str | None:
    """Validate image magic bytes regardless of client-supplied Content-Type."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_and_save_image(
    file_name: str,
    declared_mime: str | None,
    raw_bytes: bytes,
    ticket_id: str,
    upload_dir: Path,
) -> tuple[str, str, str, int]:
    """Validate extension, magic bytes, MIME, and size; save safely to disk."""
    safe_name = Path(file_name or "upload").name
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise APIError(
            HTTPStatus.BAD_REQUEST,
            f"Unsupported file extension '{ext}'. Allowed: {', '.join(sorted(ALLOWED_IMAGE_EXTS))}.",
        )
    if len(raw_bytes) == 0:
        raise APIError(HTTPStatus.BAD_REQUEST, "Uploaded file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise APIError(
            HTTPStatus.BAD_REQUEST,
            f"File size ({len(raw_bytes)} bytes) exceeds maximum limit of {MAX_UPLOAD_BYTES} bytes (5 MB).",
        )

    detected_mime = detect_image_mime(raw_bytes)
    if detected_mime is None or detected_mime not in ALLOWED_IMAGE_MIMES:
        raise APIError(
            HTTPStatus.BAD_REQUEST,
            "Invalid image file content. File signature must match PNG, JPEG, WEBP, or GIF.",
        )

    if declared_mime and declared_mime.lower() not in ALLOWED_IMAGE_MIMES and declared_mime.lower() != "application/octet-stream":
        raise APIError(
            HTTPStatus.BAD_REQUEST,
            f"Unsupported MIME type '{declared_mime}'.",
        )

    upload_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{ticket_id}_{secrets.token_hex(6)}{ext}"
    dest = upload_dir / stored_name
    dest.write_bytes(raw_bytes)
    return safe_name, detected_mime, stored_name, len(raw_bytes)


def normalize_category(value: str | None) -> str:
    if not value or not isinstance(value, str):
        raise APIError(HTTPStatus.BAD_REQUEST, "Category is required.")
    norm = value.strip().lower()
    if norm not in VALID_CATEGORIES:
        raise APIError(
            HTTPStatus.BAD_REQUEST,
            f"Invalid category '{value}'. Must be one of: {', '.join(VALID_CATEGORIES)}.",
        )
    return norm


def normalize_priority(value: str | None) -> str:
    if not value or not isinstance(value, str):
        raise APIError(HTTPStatus.BAD_REQUEST, "Priority is required.")
    mapping = {p.lower(): p for p in VALID_PRIORITIES}
    norm = mapping.get(value.strip().lower())
    if not norm:
        raise APIError(
            HTTPStatus.BAD_REQUEST,
            f"Invalid priority '{value}'. Must be one of: {', '.join(VALID_PRIORITIES)}.",
        )
    return norm


def find_duplicate_open_tickets(
    conn: sqlite3.Connection,
    location: str,
    title: str = "",
    description: str = "",
) -> dict[str, Any]:
    loc_norm = (location or "").strip().lower()
    if not loc_norm:
        return {"duplicate_warning": False, "message": "", "matches": [], "match_details": []}

    loc_prefix = loc_norm.split(" - ")[0].strip()
    open_rows = conn.execute(
        "SELECT ticket_id, title, description, location, category, priority, created_at FROM tickets WHERE status = 'Open'"
    ).fetchall()

    query_text = f"{title} {description}".strip()
    matches: list[dict[str, Any]] = []
    for row in open_rows:
        row_loc = row["location"].strip().lower()
        row_prefix = row_loc.split(" - ")[0].strip()
        exact_loc = row_loc == loc_norm
        same_zone = loc_prefix and row_prefix == loc_prefix

        if not (exact_loc or same_zone):
            continue

        sim = cosine_similarity(query_text, f"{row['title']} {row['description']}") if query_text else 1.0
        # Warn on exact location match OR strong textual similarity in same lab/zone
        if exact_loc or sim >= 0.25:
            matches.append(
                {
                    "ticket_id": row["ticket_id"],
                    "title": row["title"],
                    "location": row["location"],
                    "category": row["category"],
                    "priority": row["priority"],
                    "similarity": round(sim * 100, 1),
                }
            )

    matches.sort(key=lambda m: m["similarity"], reverse=True)
    match_ids = [m["ticket_id"] for m in matches]
    return {
        "duplicate_warning": len(matches) > 0,
        "message": (
            f"{len(matches)} similar open ticket(s) exist at or near '{location}'."
            if matches
            else "No similar open tickets found at this location."
        ),
        "matches": match_ids,
        "match_details": matches,
    }


def serialize_ticket(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    include_details: bool = False,
) -> dict[str, Any]:
    d = dict(row)
    reporter = conn.execute("SELECT name, email, department FROM users WHERE user_id = ?", (d["reporter_id"],)).fetchone()
    tech = (
        conn.execute("SELECT name, email, department FROM users WHERE user_id = ?", (d["technician_id"],)).fetchone()
        if d["technician_id"]
        else None
    )
    res_row = conn.execute("SELECT * FROM resolutions WHERE ticket_id = ?", (d["ticket_id"],)).fetchone()
    res_dict = dict(res_row) if res_row else None

    att_count = conn.execute("SELECT COUNT(*) AS c FROM attachments WHERE ticket_id = ?", (d["ticket_id"],)).fetchone()["c"]
    sla = compute_sla_info(d, res_dict)

    payload: dict[str, Any] = {
        **d,
        "admin_seen": bool(d["admin_seen"]),
        "reporter_name": reporter["name"] if reporter else d["reporter_id"],
        "technician_name": tech["name"] if tech else None,
        "attachment_count": att_count,
        "sla": sla,
        "resolution": res_dict,
    }

    if include_details:
        atts = [
            dict(a)
            for a in conn.execute(
                "SELECT attachment_id, ticket_id, file_name, file_type, file_path, file_size, uploaded_by, source, uploaded_at FROM attachments WHERE ticket_id = ? ORDER BY uploaded_at ASC",
                (d["ticket_id"],),
            ).fetchall()
        ]
        for a in atts:
            a["url"] = f"/uploads/{a['file_path']}"

        history = [
            dict(h)
            for h in conn.execute(
                """
                SELECT th.*, u.name AS changed_by_name, u.role AS changed_by_role
                FROM ticket_history th
                LEFT JOIN users u ON u.user_id = th.changed_by
                WHERE th.ticket_id = ?
                ORDER BY th.changed_at ASC, th.rowid ASC
                """,
                (d["ticket_id"],),
            ).fetchall()
        ]
        payload["attachments"] = atts
        payload["history"] = history

    return payload


class CampusRequestHandler(BaseHTTPRequestHandler):
    server_version = "SmartCampusTracker/1.0"

    @property
    def db_path(self) -> Path:
        return self.server.db_path  # type: ignore[attr-defined]

    @property
    def upload_dir(self) -> Path:
        return self.server.upload_dir  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        # Keep console logs clean during tests; override if verbose logging needed
        if getattr(self.server, "quiet", False):
            return
        super().log_message(format, *args)

    def send_json(self, status: int, data: Any) -> None:
        body = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_body_bytes(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return b""
        if length > MAX_UPLOAD_BYTES + 1024 * 256:
            raise APIError(HTTPStatus.BAD_REQUEST, "Request payload too large.")
        return self.rfile.read(length)

    def read_json_body(self) -> dict[str, Any]:
        raw = self.read_body_bytes()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise APIError(HTTPStatus.BAD_REQUEST, f"Invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise APIError(HTTPStatus.BAD_REQUEST, "JSON body must be an object.")
        return data

    def parse_multipart(self) -> tuple[dict[str, str], dict[str, tuple[str, str | None, bytes]]]:
        """Parse multipart/form-data cleanly using stdlib email.parser."""
        ctype = self.headers.get("Content-Type", "")
        raw = self.read_body_bytes()
        header_bytes = f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        msg = BytesParser(policy=email_policy).parsebytes(header_bytes + raw)
        if not msg.is_multipart():
            raise APIError(HTTPStatus.BAD_REQUEST, "Malformed multipart/form-data payload.")

        fields: dict[str, str] = {}
        files: dict[str, tuple[str, str | None, bytes]] = {}
        for part in msg.iter_parts():
            disp = part.get("Content-Disposition", "")
            name = part.get_param("name", header="content-disposition")
            if not name:
                continue
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename is not None:
                files[name] = (filename, part.get_content_type(), payload)
            else:
                fields[name] = payload.decode("utf-8", errors="replace")
        return fields, files

    def authenticate(self, conn: sqlite3.Connection, allow_query_token: bool = False) -> dict[str, Any]:
        auth_header = self.headers.get("Authorization", "")
        token = ""
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
        elif allow_query_token:
            qs = parse_qs(urlparse(self.path).query)
            token = (qs.get("token") or [""])[0].strip()

        if not token:
            raise APIError(HTTPStatus.UNAUTHORIZED, "Authentication required. Please sign in.")

        row = conn.execute(
            """
            SELECT u.user_id, u.name, u.email, u.role, u.department, s.expires_at
            FROM sessions s
            JOIN users u ON u.user_id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if not row:
            raise APIError(HTTPStatus.UNAUTHORIZED, "Invalid or expired session token.")
        if datetime.fromisoformat(row["expires_at"]) < utc_now():
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            raise APIError(HTTPStatus.UNAUTHORIZED, "Session expired. Please sign in again.")
        return {
            "user_id": row["user_id"],
            "name": row["name"],
            "email": row["email"],
            "role": row["role"],
            "department": row["department"],
            "token": token,
        }

    def require_role(self, user: dict[str, Any], *roles: str) -> None:
        if user["role"] not in roles:
            raise APIError(
                HTTPStatus.FORBIDDEN,
                f"Forbidden: requires role {', '.join(roles)}, signed in as '{user['role']}'.",
            )

    def handle_request(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)

        conn = get_connection(self.db_path)
        try:
            # Static UI routes
            if method == "GET" and (path == "/" or path.startswith("/static/")):
                self._serve_static(path)
                return

            if method == "GET" and path.startswith("/uploads/"):
                self._serve_upload(conn, path)
                return

            if method == "GET" and path == "/health":
                self.send_json(
                    HTTPStatus.OK,
                    {"status": "ok", "service": "Smart Campus & Lab Resource Issue Tracker", "time": iso_now()},
                )
                return

            # Auth routes
            if method == "POST" and path == "/auth/login":
                self._handle_login(conn)
                return
            if method == "POST" and path == "/auth/logout":
                user = self.authenticate(conn)
                conn.execute("DELETE FROM sessions WHERE token = ?", (user["token"],))
                self.send_json(HTTPStatus.OK, {"message": "Signed out."})
                return
            if method == "GET" and path == "/auth/me":
                user = self.authenticate(conn)
                self.send_json(HTTPStatus.OK, {"user": {k: v for k, v in user.items() if k != "token"}})
                return

            # Users / Technicians list (Admin only)
            if method == "GET" and path == "/users":
                user = self.authenticate(conn)
                self.require_role(user, "admin")
                role_filter = (qs.get("role") or [""])[0].strip().lower()
                if role_filter:
                    rows = conn.execute(
                        "SELECT user_id, name, email, role, department, created_at FROM users WHERE role = ? ORDER BY name",
                        (role_filter,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT user_id, name, email, role, department, created_at FROM users ORDER BY role, name"
                    ).fetchall()
                self.send_json(HTTPStatus.OK, {"users": [dict(r) for r in rows]})
                return

            # Duplicate check
            if method == "GET" and path == "/tickets/duplicate-check":
                self.authenticate(conn)
                location = (qs.get("location") or [""])[0]
                title = (qs.get("title") or [""])[0]
                description = (qs.get("description") or [""])[0]
                result = find_duplicate_open_tickets(conn, location, title, description)
                self.send_json(HTTPStatus.OK, result)
                return

            # Tickets collection
            if method == "GET" and path == "/tickets":
                user = self.authenticate(conn)
                self._handle_list_tickets(conn, user, qs)
                return
            if method == "POST" and path == "/tickets":
                user = self.authenticate(conn)
                self._handle_create_ticket(conn, user)
                return

            # Ticket single item & actions
            m_ticket = re.fullmatch(r"/tickets/([^/]+)", path)
            if method == "GET" and m_ticket:
                user = self.authenticate(conn)
                self._handle_get_ticket(conn, user, m_ticket.group(1))
                return

            m_assign = re.fullmatch(r"/tickets/([^/]+)/assign", path)
            if method == "PATCH" and m_assign:
                user = self.authenticate(conn)
                self._handle_assign_ticket(conn, user, m_assign.group(1))
                return

            m_status = re.fullmatch(r"/tickets/([^/]+)/status", path)
            if method == "PATCH" and m_status:
                user = self.authenticate(conn)
                self._handle_update_status(conn, user, m_status.group(1))
                return

            m_seen = re.fullmatch(r"/tickets/([^/]+)/seen", path)
            if method == "PATCH" and m_seen:
                user = self.authenticate(conn)
                self._handle_toggle_seen(conn, user, m_seen.group(1))
                return

            m_att = re.fullmatch(r"/tickets/([^/]+)/attachments", path)
            if method == "POST" and m_att:
                user = self.authenticate(conn)
                self._handle_upload_attachment(conn, user, m_att.group(1))
                return

            m_cam_snap = re.fullmatch(r"/tickets/([^/]+)/camera-snapshot", path)
            if method == "POST" and m_cam_snap:
                user = self.authenticate(conn)
                self._handle_camera_snapshot(conn, user, m_cam_snap.group(1))
                return

            # Dashboard metrics (Admin only)
            if method == "GET" and path == "/dashboard/metrics":
                user = self.authenticate(conn)
                self.require_role(user, "admin")
                self._handle_dashboard_metrics(conn)
                return

            # Admin Camera Inspector endpoints
            if method == "GET" and path == "/cameras":
                user = self.authenticate(conn)
                self.require_role(user, "admin")
                logs = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT l.*, u.name AS admin_name
                        FROM camera_audit_logs l
                        LEFT JOIN users u ON u.user_id = l.admin_id
                        ORDER BY l.logged_at DESC
                        LIMIT 25
                        """
                    ).fetchall()
                ]
                self.send_json(HTTPStatus.OK, {"cameras": CAMPUS_CAMERAS, "audit_logs": logs})
                return

            if method == "POST" and path == "/cameras/access-log":
                user = self.authenticate(conn)
                self.require_role(user, "admin")
                body = self.read_json_body()
                camera_id = (body.get("camera_id") or "").strip()
                action = (body.get("action") or "inspect").strip()
                ticket_id = (body.get("ticket_id") or "").strip() or None
                note = (body.get("note") or "").strip()
                if not camera_id:
                    raise APIError(HTTPStatus.BAD_REQUEST, "camera_id is required.")
                if ticket_id:
                    exists = conn.execute("SELECT 1 FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
                    if not exists:
                        raise APIError(HTTPStatus.NOT_FOUND, f"Ticket '{ticket_id}' not found.")
                log_id = f"CAMLOG-{secrets.token_hex(4).upper()}"
                conn.execute(
                    """
                    INSERT INTO camera_audit_logs (log_id, camera_id, ticket_id, admin_id, action, note, logged_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (log_id, camera_id, ticket_id, user["user_id"], action, note, iso_now()),
                )
                self.send_json(HTTPStatus.CREATED, {"log_id": log_id, "message": "Camera access logged."})
                return

            # Built-in AI Assistant & Triage endpoints (Admin only)
            m_ai_triage = re.fullmatch(r"/ai/triage/([^/]+)", path)
            if method == "GET" and m_ai_triage:
                user = self.authenticate(conn)
                self.require_role(user, "admin")
                analysis = AI_ENGINE.analyze_ticket(conn, m_ai_triage.group(1))
                if not analysis:
                    raise APIError(HTTPStatus.NOT_FOUND, f"Ticket '{m_ai_triage.group(1)}' not found.")
                self.send_json(HTTPStatus.OK, analysis)
                return

            if method == "POST" and path == "/ai/assistant":
                user = self.authenticate(conn)
                self.require_role(user, "admin")
                body = self.read_json_body()
                query = (body.get("query") or "").strip()
                result = AI_ENGINE.admin_brief_and_chat(conn, query)
                self.send_json(HTTPStatus.OK, result)
                return

            raise APIError(HTTPStatus.NOT_FOUND, f"Route {method} {path} not found.")

        except APIError as err:
            self.send_json(err.status, {"error": err.message, **err.details})
        except sqlite3.IntegrityError as exc:
            self.send_json(HTTPStatus.CONFLICT, {"error": f"Database constraint conflict: {exc}"})
        except Exception as exc:
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Internal server error: {exc}"})
        finally:
            conn.close()

    def do_GET(self) -> None:
        self.handle_request("GET")

    def do_POST(self) -> None:
        self.handle_request("POST")

    def do_PATCH(self) -> None:
        self.handle_request("PATCH")

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path == "/" else path.removeprefix("/static/")
        target = (STATIC_DIR / rel).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            raise APIError(HTTPStatus.NOT_FOUND, "Static asset not found.")
        ctype, _ = mimetypes.guess_type(str(target))
        self.send_bytes(HTTPStatus.OK, ctype or "application/octet-stream", target.read_bytes())

    def _serve_upload(self, conn: sqlite3.Connection, path: str) -> None:
        user = self.authenticate(conn, allow_query_token=True)
        filename = Path(path.removeprefix("/uploads/")).name
        row = conn.execute(
            """
            SELECT a.file_path, t.reporter_id, t.technician_id
            FROM attachments a
            JOIN tickets t ON t.ticket_id = a.ticket_id
            WHERE a.file_path = ?
            """,
            (filename,),
        ).fetchone()
        if not row:
            raise APIError(HTTPStatus.NOT_FOUND, "Attachment not found.")
        if user["role"] == "reporter" and row["reporter_id"] != user["user_id"]:
            raise APIError(HTTPStatus.FORBIDDEN, "You may not access attachments on another user's ticket.")
        if user["role"] == "technician" and row["technician_id"] != user["user_id"]:
            raise APIError(HTTPStatus.FORBIDDEN, "You may only access attachments on assigned tickets.")

        file_path = (self.upload_dir / filename).resolve()
        if not str(file_path).startswith(str(self.upload_dir.resolve())) or not file_path.is_file():
            raise APIError(HTTPStatus.NOT_FOUND, "Stored attachment file missing.")
        ctype, _ = mimetypes.guess_type(str(file_path))
        self.send_bytes(HTTPStatus.OK, ctype or "application/octet-stream", file_path.read_bytes())

    def _handle_login(self, conn: sqlite3.Connection) -> None:
        body = self.read_json_body()
        email = (body.get("email") or "").strip().lower()
        password = body.get("password") or ""
        if not email or not password:
            raise APIError(HTTPStatus.BAD_REQUEST, "Email and password are required.")

        user = conn.execute("SELECT * FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
        if not user or not verify_password(password, user["password_hash"]):
            raise APIError(HTTPStatus.UNAUTHORIZED, "Invalid email or password.")

        token = secrets.token_urlsafe(24)
        now = utc_now()
        expires = (now + timedelta(hours=12)).replace(microsecond=0).isoformat()
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user["user_id"], now.replace(microsecond=0).isoformat(), expires),
        )
        self.send_json(
            HTTPStatus.OK,
            {
                "token": token,
                "user": {
                    "user_id": user["user_id"],
                    "name": user["name"],
                    "email": user["email"],
                    "role": user["role"],
                    "department": user["department"],
                },
            },
        )

    def _handle_create_ticket(self, conn: sqlite3.Connection, user: dict[str, Any]) -> None:
        ctype = self.headers.get("Content-Type", "")
        photo_tuple: tuple[str, str | None, bytes] | None = None

        if "multipart/form-data" in ctype:
            fields, files = self.parse_multipart()
            title = (fields.get("title") or "").strip()
            description = (fields.get("description") or "").strip()
            category_raw = fields.get("category")
            priority_raw = fields.get("priority")
            location = (fields.get("location") or "").strip()
            department = (fields.get("department") or user["department"]).strip()
            photo_tuple = files.get("photo") or files.get("file")
        else:
            body = self.read_json_body()
            title = (body.get("title") or "").strip()
            description = (body.get("description") or "").strip()
            category_raw = body.get("category")
            priority_raw = body.get("priority")
            location = (body.get("location") or "").strip()
            department = (body.get("department") or user["department"]).strip()
            if body.get("photo_base64") and body.get("photo_name"):
                try:
                    raw_img = base64.b64decode(body["photo_base64"].split(",")[-1], validate=True)
                except Exception as exc:
                    raise APIError(HTTPStatus.BAD_REQUEST, f"Invalid base64 image payload: {exc}") from exc
                photo_tuple = (body["photo_name"], body.get("photo_type"), raw_img)

        missing = [
            name
            for name, val in (
                ("title", title),
                ("description", description),
                ("category", category_raw),
                ("priority", priority_raw),
                ("location", location),
            )
            if not val
        ]
        if missing:
            raise APIError(HTTPStatus.BAD_REQUEST, f"Missing required field(s): {', '.join(missing)}.")

        category = normalize_category(category_raw)
        priority = normalize_priority(priority_raw)
        max_hours = PRIORITY_MAX_HOURS[priority]

        now = utc_now().replace(microsecond=0)
        now_iso = now.isoformat()
        sla_due_iso = (now + timedelta(hours=max_hours)).isoformat()

        # Check duplicates before creating
        dup_check = find_duplicate_open_tickets(conn, location, title, description)

        conn.execute("BEGIN IMMEDIATE")
        try:
            ticket_id = next_ticket_id(conn)

            # Validate and store optional photo before committing ticket
            saved_att: tuple[str, str, str, int] | None = None
            if photo_tuple:
                saved_att = validate_and_save_image(
                    photo_tuple[0], photo_tuple[1], photo_tuple[2], ticket_id, self.upload_dir
                )

            conn.execute(
                """
                INSERT INTO tickets (
                    ticket_id, title, description, category, priority, location, department,
                    reporter_id, technician_id, status, max_resolution_hours, sla_due_at,
                    admin_seen, admin_seen_by, admin_seen_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 'Open', ?, ?, 0, NULL, NULL, ?, ?)
                """,
                (
                    ticket_id,
                    title,
                    description,
                    category,
                    priority,
                    location,
                    department,
                    user["user_id"],
                    max_hours,
                    sla_due_iso,
                    now_iso,
                    now_iso,
                ),
            )

            conn.execute(
                """
                INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                VALUES (?, ?, ?, NULL, 'Open', ?, ?)
                """,
                (
                    f"HIS-{secrets.token_hex(4).upper()}",
                    ticket_id,
                    user["user_id"],
                    f"Ticket created (Max resolution time: {max_hours:.0f}h)",
                    now_iso,
                ),
            )

            if saved_att:
                orig_name, det_mime, stored_name, size = saved_att
                conn.execute(
                    """
                    INSERT INTO attachments (attachment_id, ticket_id, file_name, file_type, file_path, file_size, uploaded_by, source, uploaded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'upload', ?)
                    """,
                    (
                        f"ATT-{secrets.token_hex(4).upper()}",
                        ticket_id,
                        orig_name,
                        det_mime,
                        stored_name,
                        size,
                        user["user_id"],
                        now_iso,
                    ),
                )

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        resp: dict[str, Any] = {
            "ticket_id": ticket_id,
            "status": "Open",
            "max_resolution_hours": max_hours,
            "sla_due_at": sla_due_iso,
            "admin_seen": False,
            "message": "Ticket created successfully",
        }
        if dup_check["duplicate_warning"]:
            resp["duplicate_warning"] = True
            resp["matches"] = dup_check["matches"]
            resp["duplicate_message"] = dup_check["message"]

        self.send_json(HTTPStatus.CREATED, resp)

    def _handle_list_tickets(self, conn: sqlite3.Connection, user: dict[str, Any], qs: dict[str, list[str]]) -> None:
        clauses: list[str] = []
        params: list[Any] = []

        # Server-side role scoping
        if user["role"] == "reporter":
            clauses.append("reporter_id = ?")
            params.append(user["user_id"])
        elif user["role"] == "technician":
            clauses.append("technician_id = ?")
            params.append(user["user_id"])

        status_f = (qs.get("status") or [""])[0].strip()
        category_f = (qs.get("category") or [""])[0].strip().lower()
        priority_f = (qs.get("priority") or [""])[0].strip()
        dept_f = (qs.get("department") or [""])[0].strip()
        seen_f = (qs.get("admin_seen") or [""])[0].strip().lower()
        date_from = (qs.get("date_from") or [""])[0].strip()
        date_to = (qs.get("date_to") or [""])[0].strip()
        q = (qs.get("q") or [""])[0].strip().lower()

        if status_f:
            clauses.append("status = ?")
            params.append(status_f)
        if category_f:
            clauses.append("category = ?")
            params.append(category_f)
        if priority_f:
            clauses.append("LOWER(priority) = LOWER(?)")
            params.append(priority_f)
        if dept_f:
            clauses.append("LOWER(department) = LOWER(?)")
            params.append(dept_f)
        if seen_f in ("true", "1", "yes"):
            clauses.append("admin_seen = 1")
        elif seen_f in ("false", "0", "no"):
            clauses.append("admin_seen = 0")
        if date_from:
            clauses.append("date(created_at) >= date(?)")
            params.append(date_from)
        if date_to:
            clauses.append("date(created_at) <= date(?)")
            params.append(date_to)
        if q:
            clauses.append("(LOWER(ticket_id) LIKE ? OR LOWER(title) LIKE ? OR LOWER(description) LIKE ? OR LOWER(location) LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM tickets {where_sql} ORDER BY created_at DESC",
            params,
        ).fetchall()
        tickets = [serialize_ticket(conn, r, include_details=False) for r in rows]
        self.send_json(HTTPStatus.OK, {"tickets": tickets, "count": len(tickets)})

    def _handle_get_ticket(self, conn: sqlite3.Connection, user: dict[str, Any], ticket_id: str) -> None:
        row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        if not row:
            raise APIError(HTTPStatus.NOT_FOUND, f"Ticket '{ticket_id}' not found.")

        if user["role"] == "reporter" and row["reporter_id"] != user["user_id"]:
            raise APIError(HTTPStatus.FORBIDDEN, "You are not permitted to view another reporter's ticket.")
        if user["role"] == "technician" and row["technician_id"] != user["user_id"]:
            raise APIError(HTTPStatus.FORBIDDEN, "Technicians may only view tickets assigned to them.")

        payload = serialize_ticket(conn, row, include_details=True)
        if user["role"] == "admin":
            payload["ai_analysis"] = AI_ENGINE.analyze_ticket(conn, ticket_id)
        self.send_json(HTTPStatus.OK, {"ticket": payload})

    def _handle_assign_ticket(self, conn: sqlite3.Connection, user: dict[str, Any], ticket_id: str) -> None:
        self.require_role(user, "admin")
        body = self.read_json_body()
        technician_id = (body.get("technician_id") or "").strip()
        note = (body.get("note") or "").strip()
        if not technician_id:
            raise APIError(HTTPStatus.BAD_REQUEST, "technician_id is required.")

        tech = conn.execute("SELECT user_id, name, role FROM users WHERE user_id = ?", (technician_id,)).fetchone()
        if not tech:
            raise APIError(HTTPStatus.NOT_FOUND, f"Technician user '{technician_id}' not found.")
        if tech["role"] != "technician":
            raise APIError(
                HTTPStatus.BAD_REQUEST,
                f"User '{tech['name']}' has role '{tech['role']}'. Tickets can only be assigned to a Technician.",
            )

        now_iso = iso_now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            ticket = conn.execute("SELECT ticket_id, status FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if not ticket:
                conn.execute("ROLLBACK")
                raise APIError(HTTPStatus.NOT_FOUND, f"Ticket '{ticket_id}' not found.")

            # Atomic conditional update prevents concurrent double-assignment (T14)
            cur = conn.execute(
                """
                UPDATE tickets
                SET technician_id = ?, status = 'Assigned', updated_at = ?
                WHERE ticket_id = ? AND status = 'Open'
                """,
                (technician_id, now_iso, ticket_id),
            )
            if cur.rowcount == 0:
                conn.execute("ROLLBACK")
                raise APIError(
                    HTTPStatus.CONFLICT,
                    f"Cannot assign ticket '{ticket_id}': ticket status is '{ticket['status']}', expected 'Open'.",
                )

            hist_note = note or f"Assigned to {tech['name']} ({technician_id})"
            conn.execute(
                """
                INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                VALUES (?, ?, ?, 'Open', 'Assigned', ?, ?)
                """,
                (f"HIS-{secrets.token_hex(4).upper()}", ticket_id, user["user_id"], hist_note, now_iso),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        updated = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        self.send_json(HTTPStatus.OK, {"message": "Ticket assigned successfully.", "ticket": serialize_ticket(conn, updated)})

    def _handle_update_status(self, conn: sqlite3.Connection, user: dict[str, Any], ticket_id: str) -> None:
        body = self.read_json_body()
        next_status = (body.get("status") or "").strip()
        note = (body.get("note") or "").strip()
        resolution_note = (body.get("resolution_note") or "").strip()
        reason = (body.get("reason") or note).strip()

        if next_status not in ("Open", "Assigned", "In Progress", "Resolved"):
            raise APIError(HTTPStatus.BAD_REQUEST, f"Invalid target status '{next_status}'.")

        now_iso = iso_now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                raise APIError(HTTPStatus.NOT_FOUND, f"Ticket '{ticket_id}' not found.")

            current_status = row["status"]

            # Return/reassign to Open by Admin
            if next_status == "Open" and current_status in ("Assigned", "In Progress"):
                self.require_role(user, "admin")
                if not reason:
                    raise APIError(HTTPStatus.BAD_REQUEST, "A reason is required when returning or reassigning a ticket.")
                cur = conn.execute(
                    """
                    UPDATE tickets
                    SET status = 'Open', technician_id = NULL, updated_at = ?
                    WHERE ticket_id = ? AND status = ?
                    """,
                    (now_iso, ticket_id, current_status),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise APIError(HTTPStatus.CONFLICT, "Ticket status changed concurrently; please retry.")
                conn.execute(
                    """
                    INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, ?, 'Open', ?, ?)
                    """,
                    (f"HIS-{secrets.token_hex(4).upper()}", ticket_id, user["user_id"], current_status, f"Returned to Open: {reason}", now_iso),
                )

            # Assigned -> In Progress (Assigned Technician or Admin override per Part 1.2)
            elif current_status == "Assigned" and next_status == "In Progress":
                if user["role"] == "technician":
                    if row["technician_id"] != user["user_id"]:
                        raise APIError(HTTPStatus.FORBIDDEN, "Only the assigned Technician may start work on this ticket.")
                elif user["role"] != "admin":
                    raise APIError(HTTPStatus.FORBIDDEN, "Reporter cannot change ticket status.")

                cur = conn.execute(
                    "UPDATE tickets SET status = 'In Progress', updated_at = ? WHERE ticket_id = ? AND status = 'Assigned'",
                    (now_iso, ticket_id),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise APIError(HTTPStatus.CONFLICT, "Ticket status changed concurrently; please retry.")
                conn.execute(
                    """
                    INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, 'Assigned', 'In Progress', ?, ?)
                    """,
                    (f"HIS-{secrets.token_hex(4).upper()}", ticket_id, user["user_id"], note or "Work started", now_iso),
                )

            # In Progress -> Resolved (Assigned Technician)
            elif current_status == "In Progress" and next_status == "Resolved":
                if user["role"] != "technician" or row["technician_id"] != user["user_id"]:
                    raise APIError(HTTPStatus.FORBIDDEN, "Only the assigned Technician may resolve this ticket.")
                if not resolution_note:
                    raise APIError(HTTPStatus.BAD_REQUEST, "resolution_note is required to mark a ticket Resolved.")

                cur = conn.execute(
                    "UPDATE tickets SET status = 'Resolved', updated_at = ? WHERE ticket_id = ? AND status = 'In Progress'",
                    (now_iso, ticket_id),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise APIError(HTTPStatus.CONFLICT, "Ticket status changed concurrently; please retry.")

                conn.execute(
                    """
                    INSERT INTO resolutions (resolution_id, ticket_id, technician_id, resolution_note, resolved_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (f"RES-{secrets.token_hex(4).upper()}", ticket_id, user["user_id"], resolution_note, now_iso),
                )
                conn.execute(
                    """
                    INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, 'In Progress', 'Resolved', ?, ?)
                    """,
                    (f"HIS-{secrets.token_hex(4).upper()}", ticket_id, user["user_id"], resolution_note, now_iso),
                )

            # Progress note while In Progress
            elif current_status == "In Progress" and next_status == "In Progress" and note:
                if user["role"] != "technician" or row["technician_id"] != user["user_id"]:
                    raise APIError(HTTPStatus.FORBIDDEN, "Only the assigned Technician may add progress notes.")
                conn.execute("UPDATE tickets SET updated_at = ? WHERE ticket_id = ?", (now_iso, ticket_id))
                conn.execute(
                    """
                    INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, 'In Progress', 'In Progress', ?, ?)
                    """,
                    (f"HIS-{secrets.token_hex(4).upper()}", ticket_id, user["user_id"], f"Progress note: {note}", now_iso),
                )
            else:
                conn.execute("ROLLBACK")
                raise APIError(
                    HTTPStatus.BAD_REQUEST,
                    f"Invalid status transition from '{current_status}' to '{next_status}'.",
                )

            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        updated = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        self.send_json(HTTPStatus.OK, {"message": f"Ticket status updated to {next_status}.", "ticket": serialize_ticket(conn, updated, include_details=True)})

    def _handle_toggle_seen(self, conn: sqlite3.Connection, user: dict[str, Any], ticket_id: str) -> None:
        self.require_role(user, "admin")
        body = self.read_json_body()
        if "admin_seen" not in body or not isinstance(body["admin_seen"], bool):
            raise APIError(HTTPStatus.BAD_REQUEST, "Boolean field 'admin_seen' is required.")
        seen_val = 1 if body["admin_seen"] else 0
        now_iso = iso_now()

        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT status, admin_seen FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                raise APIError(HTTPStatus.NOT_FOUND, f"Ticket '{ticket_id}' not found.")

            conn.execute(
                """
                UPDATE tickets
                SET admin_seen = ?, admin_seen_by = ?, admin_seen_at = ?, updated_at = ?
                WHERE ticket_id = ?
                """,
                (seen_val, user["user_id"] if seen_val else None, now_iso if seen_val else None, now_iso, ticket_id),
            )
            note = "Admin checked 'Seen' on this issue" if seen_val else "Admin unchecked 'Seen' on this issue"
            conn.execute(
                """
                INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (f"HIS-{secrets.token_hex(4).upper()}", ticket_id, user["user_id"], row["status"], row["status"], note, now_iso),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        updated = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        self.send_json(HTTPStatus.OK, {"message": note, "ticket": serialize_ticket(conn, updated, include_details=True)})

    def _handle_upload_attachment(self, conn: sqlite3.Connection, user: dict[str, Any], ticket_id: str) -> None:
        row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        if not row:
            raise APIError(HTTPStatus.NOT_FOUND, f"Ticket '{ticket_id}' not found.")
        if user["role"] == "reporter" and row["reporter_id"] != user["user_id"]:
            raise APIError(HTTPStatus.FORBIDDEN, "Cannot attach files to another reporter's ticket.")
        if user["role"] == "technician" and row["technician_id"] != user["user_id"]:
            raise APIError(HTTPStatus.FORBIDDEN, "Technicians may only attach files to assigned tickets.")

        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" in ctype:
            _, files = self.parse_multipart()
            file_tuple = files.get("file") or files.get("photo")
            if not file_tuple:
                raise APIError(HTTPStatus.BAD_REQUEST, "No file field found in multipart upload.")
            fname, fmime, raw = file_tuple
        else:
            body = self.read_json_body()
            fname = body.get("file_name") or "photo.png"
            fmime = body.get("file_type")
            b64 = body.get("data_base64") or ""
            if not b64:
                raise APIError(HTTPStatus.BAD_REQUEST, "Image file or data_base64 is required.")
            try:
                raw = base64.b64decode(b64.split(",")[-1], validate=True)
            except Exception as exc:
                raise APIError(HTTPStatus.BAD_REQUEST, f"Invalid base64 image data: {exc}") from exc

        orig_name, det_mime, stored_name, size = validate_and_save_image(fname, fmime, raw, ticket_id, self.upload_dir)
        now_iso = iso_now()
        att_id = f"ATT-{secrets.token_hex(4).upper()}"
        conn.execute(
            """
            INSERT INTO attachments (attachment_id, ticket_id, file_name, file_type, file_path, file_size, uploaded_by, source, uploaded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'upload', ?)
            """,
            (att_id, ticket_id, orig_name, det_mime, stored_name, size, user["user_id"], now_iso),
        )
        self.send_json(
            HTTPStatus.CREATED,
            {
                "attachment_id": att_id,
                "ticket_id": ticket_id,
                "file_name": orig_name,
                "file_type": det_mime,
                "url": f"/uploads/{stored_name}",
                "message": "Attachment uploaded successfully.",
            },
        )

    def _handle_camera_snapshot(self, conn: sqlite3.Connection, user: dict[str, Any], ticket_id: str) -> None:
        self.require_role(user, "admin")
        row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        if not row:
            raise APIError(HTTPStatus.NOT_FOUND, f"Ticket '{ticket_id}' not found.")

        body = self.read_json_body()
        camera_id = (body.get("camera_id") or "CAM-DEVICE-LOCAL").strip()
        note = (body.get("note") or f"Admin captured camera snapshot from {camera_id}").strip()
        b64 = body.get("image_base64") or ""
        fname = body.get("file_name") or f"camera_{camera_id.lower()}.png"
        if not b64:
            raise APIError(HTTPStatus.BAD_REQUEST, "image_base64 snapshot is required.")

        try:
            raw = base64.b64decode(b64.split(",")[-1], validate=True)
        except Exception as exc:
            raise APIError(HTTPStatus.BAD_REQUEST, f"Invalid base64 snapshot: {exc}") from exc

        orig_name, det_mime, stored_name, size = validate_and_save_image(fname, None, raw, ticket_id, self.upload_dir)
        now_iso = iso_now()
        att_id = f"ATT-{secrets.token_hex(4).upper()}"
        log_id = f"CAMLOG-{secrets.token_hex(4).upper()}"

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT INTO attachments (attachment_id, ticket_id, file_name, file_type, file_path, file_size, uploaded_by, source, uploaded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'admin_camera', ?)
                """,
                (att_id, ticket_id, orig_name, det_mime, stored_name, size, user["user_id"], now_iso),
            )
            conn.execute(
                """
                INSERT INTO camera_audit_logs (log_id, camera_id, ticket_id, admin_id, action, note, logged_at)
                VALUES (?, ?, ?, ?, 'capture_snapshot', ?, ?)
                """,
                (log_id, camera_id, ticket_id, user["user_id"], note, now_iso),
            )
            conn.execute(
                """
                INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (f"HIS-{secrets.token_hex(4).upper()}", ticket_id, user["user_id"], row["status"], row["status"], note, now_iso),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        self.send_json(
            HTTPStatus.CREATED,
            {
                "attachment_id": att_id,
                "log_id": log_id,
                "url": f"/uploads/{stored_name}",
                "message": "Camera snapshot attached to ticket.",
            },
        )

    def _handle_dashboard_metrics(self, conn: sqlite3.Connection) -> None:
        all_rows = conn.execute("SELECT * FROM tickets").fetchall()
        res_rows = {
            r["ticket_id"]: dict(r)
            for r in conn.execute("SELECT * FROM resolutions").fetchall()
        }

        open_tickets = [r for r in all_rows if r["status"] != "Resolved"]
        resolved_tickets = [r for r in all_rows if r["status"] == "Resolved"]

        durations: list[float] = []
        breached_count = 0
        for r in all_rows:
            rd = dict(r)
            sla = compute_sla_info(rd, res_rows.get(rd["ticket_id"]))
            if sla["sla_breached"]:
                breached_count += 1
            if rd["status"] == "Resolved" and rd["ticket_id"] in res_rows:
                durations.append(sla["elapsed_hours"])

        avg_res_h = round(sum(durations) / len(durations), 2) if durations else 0.0
        max_res_h_observed = round(max(durations), 2) if durations else 0.0
        max_allowed_ceiling_h = max((float(r["max_resolution_hours"]) for r in open_tickets), default=48.0)

        status_counts = {s: sum(1 for r in all_rows if r["status"] == s) for s in ("Open", "Assigned", "In Progress", "Resolved")}
        unseen_active = sum(1 for r in open_tickets if not r["admin_seen"])

        by_category: dict[str, int] = {}
        by_priority: dict[str, int] = {}
        by_department: dict[str, int] = {}
        for r in all_rows:
            by_category[r["category"]] = by_category.get(r["category"], 0) + 1
            by_priority[r["priority"]] = by_priority.get(r["priority"], 0) + 1
            by_department[r["department"]] = by_department.get(r["department"], 0) + 1

        techs = conn.execute("SELECT user_id, name, department FROM users WHERE role = 'technician' ORDER BY name").fetchall()
        tech_workload = []
        for t in techs:
            assigned_cnt = sum(1 for r in open_tickets if r["technician_id"] == t["user_id"] and r["status"] == "Assigned")
            in_prog_cnt = sum(1 for r in open_tickets if r["technician_id"] == t["user_id"] and r["status"] == "In Progress")
            resolved_cnt = sum(1 for r in resolved_tickets if r["technician_id"] == t["user_id"])
            tech_workload.append(
                {
                    "user_id": t["user_id"],
                    "name": t["name"],
                    "department": t["department"],
                    "assigned": assigned_cnt,
                    "in_progress": in_prog_cnt,
                    "active_total": assigned_cnt + in_prog_cnt,
                    "resolved_total": resolved_cnt,
                }
            )

        self.send_json(
            HTTPStatus.OK,
            {
                "total_tickets": len(all_rows),
                "open_ticket_count": len(open_tickets),
                "resolved_ticket_count": len(resolved_tickets),
                "unseen_active_count": unseen_active,
                "average_resolution_hours": avg_res_h,
                "max_resolution_hours_observed": max_res_h_observed,
                "max_sla_ceiling_hours": max_allowed_ceiling_h,
                "sla_breached_count": breached_count,
                "priority_max_hours_policy": PRIORITY_MAX_HOURS,
                "status_counts": status_counts,
                "by_category": by_category,
                "by_priority": by_priority,
                "by_department": by_department,
                "technician_workload": tech_workload,
            },
        )


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: Path | str = DEFAULT_DB_PATH,
    upload_dir: Path = UPLOAD_DIR,
    seed: bool = True,
    quiet: bool = False,
) -> ThreadingHTTPServer:
    init_db(db_path, seed=seed)
    server = ThreadingHTTPServer((host, port), CampusRequestHandler)
    server.db_path = Path(db_path)  # type: ignore[attr-defined]
    server.upload_dir = Path(upload_dir)  # type: ignore[attr-defined]
    server.quiet = quiet  # type: ignore[attr-defined]
    return server


if __name__ == "__main__":
    srv = create_server(host="127.0.0.1", port=8000, seed=True, quiet=False)
    print("Smart Campus & Lab Resource Issue Tracker running at http://127.0.0.1:8000")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
        srv.server_close()
