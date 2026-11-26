"""Database schema, seed data, and transactional operations for Smart Campus Tracker."""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "campus_tracker.db"
UPLOAD_DIR = BASE_DIR / "uploads"

VALID_ROLES = ("reporter", "technician", "admin")
VALID_CATEGORIES = ("hardware", "software", "network", "facility")
VALID_PRIORITIES = ("Low", "Medium", "High", "Critical")
VALID_STATUSES = ("Open", "Assigned", "In Progress", "Resolved")

# Maximum allowed resolution time (SLA ceiling in hours) per priority
PRIORITY_MAX_HOURS: dict[str, float] = {
    "Critical": 4.0,
    "High": 12.0,
    "Medium": 24.0,
    "Low": 48.0,
}

# Campus / Lab Camera registry accessible by Admins
CAMPUS_CAMERAS: list[dict[str, str]] = [
    {
        "camera_id": "CAM-CSE-AI-01",
        "name": "CSE AI Lab — Workstation Row A",
        "location": "CSE AI Lab",
        "department": "CSE (AI&ML)",
        "type": "lab_cctv",
        "status": "online",
    },
    {
        "camera_id": "CAM-NET-02",
        "name": "Core Network Rack & Switch Closet",
        "location": "Server Room B2",
        "department": "IT Infrastructure",
        "type": "lab_cctv",
        "status": "online",
    },
    {
        "camera_id": "CAM-PHY-03",
        "name": "Physics & Electronics Instrumentation Bench",
        "location": "Physics Lab 104",
        "department": "Science & Humanities",
        "type": "lab_cctv",
        "status": "online",
    },
    {
        "camera_id": "CAM-FAC-04",
        "name": "Chill Yard & Main Block Corridor",
        "location": "Main Block",
        "department": "Facilities",
        "type": "lab_cctv",
        "status": "online",
    },
    {
        "camera_id": "CAM-DEVICE-LOCAL",
        "name": "Admin Live Device Camera (WebRTC)",
        "location": "On-Site Mobile / Laptop Inspection",
        "department": "All",
        "type": "webrtc_device",
        "status": "ready",
    },
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().replace(microsecond=0).isoformat()


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 10000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    if "$" not in stored:
        return False
    salt, expected = stored.split("$", 1)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 10000).hex()
    return secrets.compare_digest(digest, expected)


def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(db_path: Path | str = DEFAULT_DB_PATH, seed: bool = True) -> None:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_connection(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('reporter', 'technician', 'admin')),
                department TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tickets (
                ticket_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                category TEXT NOT NULL CHECK(category IN ('hardware', 'software', 'network', 'facility')),
                priority TEXT NOT NULL CHECK(priority IN ('Low', 'Medium', 'High', 'Critical')),
                location TEXT NOT NULL,
                department TEXT NOT NULL,
                reporter_id TEXT NOT NULL REFERENCES users(user_id),
                technician_id TEXT REFERENCES users(user_id),
                status TEXT NOT NULL CHECK(status IN ('Open', 'Assigned', 'In Progress', 'Resolved')),
                max_resolution_hours REAL NOT NULL,
                sla_due_at TEXT NOT NULL,
                admin_seen INTEGER NOT NULL DEFAULT 0 CHECK(admin_seen IN (0, 1)),
                admin_seen_by TEXT REFERENCES users(user_id),
                admin_seen_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS attachments (
                attachment_id TEXT PRIMARY KEY,
                ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id) ON DELETE CASCADE,
                file_name TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                uploaded_by TEXT REFERENCES users(user_id),
                source TEXT NOT NULL DEFAULT 'upload',
                uploaded_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ticket_history (
                history_id TEXT PRIMARY KEY,
                ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id) ON DELETE CASCADE,
                changed_by TEXT NOT NULL REFERENCES users(user_id),
                old_status TEXT,
                new_status TEXT NOT NULL,
                note TEXT NOT NULL,
                changed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS resolutions (
                resolution_id TEXT PRIMARY KEY,
                ticket_id TEXT NOT NULL UNIQUE REFERENCES tickets(ticket_id) ON DELETE CASCADE,
                technician_id TEXT NOT NULL REFERENCES users(user_id),
                resolution_note TEXT NOT NULL,
                resolved_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS camera_audit_logs (
                log_id TEXT PRIMARY KEY,
                camera_id TEXT NOT NULL,
                ticket_id TEXT REFERENCES tickets(ticket_id) ON DELETE SET NULL,
                admin_id TEXT NOT NULL REFERENCES users(user_id),
                action TEXT NOT NULL,
                note TEXT,
                logged_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ticket_seq (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_num INTEGER NOT NULL
            );
            """
        )
        if seed:
            seed_demo_data(conn)
    finally:
        conn.close()


def next_ticket_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT last_num FROM ticket_seq WHERE id = 1").fetchone()
    if row is None:
        conn.execute("INSERT INTO ticket_seq (id, last_num) VALUES (1, 100)")
        num = 101
    else:
        num = row["last_num"] + 1
    conn.execute("UPDATE ticket_seq SET last_num = ? WHERE id = 1", (num,))
    return f"TKT-{num}"


def seed_demo_data(conn: sqlite3.Connection) -> None:
    existing = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    if existing > 0:
        return

    now = utc_now()
    now_iso = now.replace(microsecond=0).isoformat()

    users = [
        ("USR-REP-1", "Aarav Kumar (Student)", "aarav@campus.edu", "demo123", "reporter", "CSE (AI&ML)"),
        ("USR-REP-2", "Meera Nair (Faculty)", "meera@campus.edu", "demo123", "reporter", "Science & Humanities"),
        ("USR-TECH-1", "Priya Sharma (Lab Tech)", "priya@campus.edu", "demo123", "technician", "CSE (AI&ML)"),
        ("USR-TECH-2", "Karthik Raj (Net Tech)", "karthik@campus.edu", "demo123", "technician", "IT Infrastructure"),
        ("USR-TECH-3", "Suresh Babu (Facilities)", "suresh@campus.edu", "demo123", "technician", "Facilities"),
        ("USR-ADM-1", "Dr. Deepa Rao (Admin)", "admin@campus.edu", "admin123", "admin", "Administration"),
        ("USR-ADM-2", "Vikram Menon (Ops Admin)", "opsadmin@campus.edu", "admin123", "admin", "Administration"),
    ]

    conn.execute("BEGIN IMMEDIATE")
    try:
        for uid, name, email, pw, role, dept in users:
            conn.execute(
                """
                INSERT INTO users (user_id, name, email, password_hash, role, department, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, name, email, hash_password(pw), role, dept, now_iso),
            )

        # Seed historical resolved tickets + active tickets for rich AI training, metrics, and duplicate detection
        conn.execute("INSERT INTO ticket_seq (id, last_num) VALUES (1, 199)")

        demo_tickets = [
            # Resolved tickets (give AI real historical data + realistic dashboard avg/max resolution times)
            {
                "ticket_id": "TKT-191",
                "title": "Lab PC monitor flickering and BIOS beep",
                "description": "Display flickers continuously and system emits 3 short beeps on boot.",
                "category": "hardware",
                "priority": "High",
                "location": "CSE AI Lab - PC-04",
                "department": "CSE (AI&ML)",
                "reporter_id": "USR-REP-1",
                "technician_id": "USR-TECH-1",
                "status": "Resolved",
                "admin_seen": 1,
                "created_offset_h": -30.0,
                "resolved_offset_h": -26.5,
                "resolution_note": "Reseated loose RAM module and replaced faulty HDMI cable.",
            },
            {
                "ticket_id": "TKT-192",
                "title": "Python CUDA driver mismatch in TensorFlow env",
                "description": "GPU notebooks fail with cuDNN version error on workstation.",
                "category": "software",
                "priority": "Medium",
                "location": "CSE AI Lab - PC-08",
                "department": "CSE (AI&ML)",
                "reporter_id": "USR-REP-1",
                "technician_id": "USR-TECH-1",
                "status": "Resolved",
                "admin_seen": 1,
                "created_offset_h": -22.0,
                "resolved_offset_h": -19.0,
                "resolution_note": "Updated NVIDIA driver and pinned matching CUDA toolkit inside conda env.",
            },
            {
                "ticket_id": "TKT-193",
                "title": "Wi-Fi packet drop and slow DNS in Physics block",
                "description": "Campus Wi-Fi disconnects every 10 minutes during lab practicals.",
                "category": "network",
                "priority": "High",
                "location": "Physics Lab 104",
                "department": "Science & Humanities",
                "reporter_id": "USR-REP-2",
                "technician_id": "USR-TECH-2",
                "status": "Resolved",
                "admin_seen": 1,
                "created_offset_h": -18.0,
                "resolved_offset_h": -12.5,
                "resolution_note": "Replaced PoE injector on AP-104 and updated VLAN DHCP lease config.",
            },
            {
                "ticket_id": "TKT-194",
                "title": "AC water leakage near Main Block corridor",
                "description": "Split AC unit dripping water onto electrical conduit near entrance.",
                "category": "facility",
                "priority": "Critical",
                "location": "Main Block - Corridor 2",
                "department": "Facilities",
                "reporter_id": "USR-REP-2",
                "technician_id": "USR-TECH-3",
                "status": "Resolved",
                "admin_seen": 1,
                "created_offset_h": -10.0,
                "resolved_offset_h": -7.5,
                "resolution_note": "Cleared clogged drain pipe and insulated condensation tray.",
            },
            # Active tickets (Open, Assigned, In Progress)
            {
                "ticket_id": "TKT-197",
                "title": "Core switch port blinking amber in Server Room",
                "description": "Switch port 14 dropping packets to CSE AI Lab VLAN.",
                "category": "network",
                "priority": "Critical",
                "location": "Server Room B2",
                "department": "IT Infrastructure",
                "reporter_id": "USR-REP-2",
                "technician_id": "USR-TECH-2",
                "status": "In Progress",
                "admin_seen": 1,
                "created_offset_h": -3.2,
                "resolved_offset_h": None,
                "resolution_note": None,
            },
            {
                "ticket_id": "TKT-198",
                "title": "Lab PC not starting at workstation",
                "description": "Workstation PC-12 does not power on even when UPS indicator is green.",
                "category": "hardware",
                "priority": "High",
                "location": "CSE AI Lab - PC-12",
                "department": "CSE (AI&ML)",
                "reporter_id": "USR-REP-1",
                "technician_id": None,
                "status": "Open",
                "admin_seen": 0,
                "created_offset_h": -1.5,
                "resolved_offset_h": None,
                "resolution_note": None,
            },
            {
                "ticket_id": "TKT-199",
                "title": "Oscilloscope calibration knob jammed",
                "description": "Timebase dial stuck on bench 3 digital oscilloscope.",
                "category": "hardware",
                "priority": "Medium",
                "location": "Physics Lab 104",
                "department": "Science & Humanities",
                "reporter_id": "USR-REP-2",
                "technician_id": "USR-TECH-1",
                "status": "Assigned",
                "admin_seen": 1,
                "created_offset_h": -5.0,
                "resolved_offset_h": None,
                "resolution_note": None,
            },
        ]

        for t in demo_tickets:
            created_dt = (now + timedelta(hours=t["created_offset_h"])).replace(microsecond=0)
            max_h = PRIORITY_MAX_HOURS[t["priority"]]
            sla_due_dt = (created_dt + timedelta(hours=max_h)).replace(microsecond=0)
            updated_dt = (
                (now + timedelta(hours=t["resolved_offset_h"])).replace(microsecond=0)
                if t["resolved_offset_h"] is not None
                else created_dt
            )
            seen_by = "USR-ADM-1" if t["admin_seen"] else None
            seen_at = created_dt.isoformat() if t["admin_seen"] else None

            conn.execute(
                """
                INSERT INTO tickets (
                    ticket_id, title, description, category, priority, location, department,
                    reporter_id, technician_id, status, max_resolution_hours, sla_due_at,
                    admin_seen, admin_seen_by, admin_seen_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    t["ticket_id"],
                    t["title"],
                    t["description"],
                    t["category"],
                    t["priority"],
                    t["location"],
                    t["department"],
                    t["reporter_id"],
                    t["technician_id"],
                    t["status"],
                    max_h,
                    sla_due_dt.isoformat(),
                    t["admin_seen"],
                    seen_by,
                    seen_at,
                    created_dt.isoformat(),
                    updated_dt.isoformat(),
                ),
            )

            # History entries
            conn.execute(
                """
                INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"HIS-{secrets.token_hex(4).upper()}",
                    t["ticket_id"],
                    t["reporter_id"],
                    None,
                    "Open",
                    "Ticket created by reporter",
                    created_dt.isoformat(),
                ),
            )

            if t["status"] in ("Assigned", "In Progress", "Resolved") and t["technician_id"]:
                assign_dt = (created_dt + timedelta(minutes=15)).replace(microsecond=0)
                conn.execute(
                    """
                    INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"HIS-{secrets.token_hex(4).upper()}",
                        t["ticket_id"],
                        "USR-ADM-1",
                        "Open",
                        "Assigned",
                        f"Assigned to {t['technician_id']}",
                        assign_dt.isoformat(),
                    ),
                )

            if t["status"] in ("In Progress", "Resolved") and t["technician_id"]:
                prog_dt = (created_dt + timedelta(minutes=30)).replace(microsecond=0)
                conn.execute(
                    """
                    INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"HIS-{secrets.token_hex(4).upper()}",
                        t["ticket_id"],
                        t["technician_id"],
                        "Assigned",
                        "In Progress",
                        "Technician started investigation",
                        prog_dt.isoformat(),
                    ),
                )

            if t["status"] == "Resolved" and t["resolved_offset_h"] is not None:
                res_dt = (now + timedelta(hours=t["resolved_offset_h"])).replace(microsecond=0)
                conn.execute(
                    """
                    INSERT INTO ticket_history (history_id, ticket_id, changed_by, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"HIS-{secrets.token_hex(4).upper()}",
                        t["ticket_id"],
                        t["technician_id"],
                        "In Progress",
                        "Resolved",
                        t["resolution_note"] or "Issue resolved",
                        res_dt.isoformat(),
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO resolutions (resolution_id, ticket_id, technician_id, resolution_note, resolved_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        f"RES-{secrets.token_hex(4).upper()}",
                        t["ticket_id"],
                        t["technician_id"],
                        t["resolution_note"] or "Issue resolved",
                        res_dt.isoformat(),
                    ),
                )

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def compute_sla_info(ticket_row: dict[str, Any], resolution_row: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute max resolution time, elapsed hours, remaining hours, and SLA breach state."""
    created_dt = datetime.fromisoformat(ticket_row["created_at"])
    due_dt = datetime.fromisoformat(ticket_row["sla_due_at"])
    max_h = float(ticket_row["max_resolution_hours"])

    if ticket_row["status"] == "Resolved" and resolution_row:
        end_dt = datetime.fromisoformat(resolution_row["resolved_at"])
        elapsed_h = max(0.0, (end_dt - created_dt).total_seconds() / 3600.0)
        remaining_h = max_h - elapsed_h
        breached = elapsed_h > max_h
        label = (
            f"Resolved in {elapsed_h:.2f}h (Max {max_h:.0f}h — Breached)"
            if breached
            else f"Resolved in {elapsed_h:.2f}h (Within {max_h:.0f}h max)"
        )
    else:
        now = utc_now()
        elapsed_h = max(0.0, (now - created_dt).total_seconds() / 3600.0)
        remaining_h = (due_dt - now).total_seconds() / 3600.0
        breached = remaining_h < 0
        if breached:
            label = f"OVERDUE by {abs(remaining_h):.1f}h (Max {max_h:.0f}h)"
        else:
            label = f"{remaining_h:.1f}h left of {max_h:.0f}h max"

    return {
        "max_resolution_hours": max_h,
        "sla_due_at": ticket_row["sla_due_at"],
        "elapsed_hours": round(elapsed_h, 2),
        "remaining_hours": round(remaining_h, 2),
        "sla_breached": breached,
        "sla_label": label,
    }
