# Smart Campus & Lab Resource Issue Tracker — Project Report

**Event:** IT HAPPENS @ RAALE #15 (Rathinam Technical Campus)  
**Date:** 26 November 2026  

---

## 1. What We Built
We built a full-stack **Smart Campus & Lab Resource Issue Tracker** (`server.py`, `db.py`, `ai_engine.py`, `static/`) with role-based access control, an enforced ticket lifecycle, SLA maximum resolution time tracking, an Admin Seen review checkbox, an Admin-only Camera Inspector (WebRTC device camera + lab feed inspection & snapshot attachment), and a built-in local AI triage/assistant model.

## 2. Roles and Permissions
All permissions are enforced on the server in `server.py` (never solely in UI controls):
- **Reporter (Student / Staff):** Create tickets with optional validated photo evidence, check similar open tickets before submission, and view/track only their own tickets (`403 Forbidden` on other reporters' tickets or admin/camera/AI endpoints).
- **Technician:** View and filter tickets assigned to them, transition `Assigned -> In Progress`, add progress notes, and resolve tickets with a mandatory resolution note (`403 Forbidden` on unassigned tickets or admin endpoints).
- **Admin:** View and filter all campus tickets, assign `Open` tickets to valid `Technician` accounts, return active tickets to `Open` with a documented reason, toggle the **Admin Seen** checkbox, inspect dashboard metrics, query the **Built-in AI Assistant**, and access the **Admin Camera Inspector**.

## 3. Data Model
Stored in SQLite (`campus_tracker.db`) with WAL mode and foreign keys enabled (`db.py`):
- **users:** `user_id`, `name`, `email` (unique), `password_hash`, `role` (`reporter` | `technician` | `admin`), `department`, `created_at`
- **sessions:** `token`, `user_id`, `created_at`, `expires_at`
- **tickets:** `ticket_id`, `title`, `description`, `category` (`hardware` | `software` | `network` | `facility`), `priority` (`Low` | `Medium` | `High` | `Critical`), `location`, `department`, `reporter_id`, `technician_id`, `status` (`Open` | `Assigned` | `In Progress` | `Resolved`), `max_resolution_hours`, `sla_due_at`, `admin_seen`, `admin_seen_by`, `admin_seen_at`, `created_at`, `updated_at`
- **attachments:** `attachment_id`, `ticket_id`, `file_name`, `file_type`, `file_path`, `file_size`, `uploaded_by`, `source` (`upload` | `admin_camera`), `uploaded_at`
- **ticket_history:** Append-only log (`history_id`, `ticket_id`, `changed_by`, `old_status`, `new_status`, `note`, `changed_at`)
- **resolutions:** `resolution_id`, `ticket_id` (unique), `technician_id`, `resolution_note`, `resolved_at`
- **camera_audit_logs:** `log_id`, `camera_id`, `ticket_id`, `admin_id`, `action`, `note`, `logged_at`

## 4. Ticket Workflow & Added Features
- **Creation & Duplicate Warning:** Validates required fields, category, priority, and optional image bytes/size (`<= 5 MB`), assigns SLA **Max Resolution Time** (`Critical`: 4h, `High`: 12h, `Medium`: 24h, `Low`: 48h), and warns on similar `Open` tickets at the same location using location matching + TF-IDF cosine similarity without silently merging.
- **Lifecycle Pipeline:** Strictly enforces `Open -> Assigned -> In Progress -> Resolved` (plus Admin return `Assigned / In Progress -> Open` with required reason).
- **Atomic Assignment:** Uses SQLite `BEGIN IMMEDIATE` + `WHERE ticket_id = ? AND status = 'Open'` so concurrent Admin assignments cannot double-assign a ticket.
- **Admin Seen Checkbox:** `PATCH /tickets/{id}/seen` lets Admins mark/unmark whether they have reviewed an issue and logs every toggle in `ticket_history`.
- **Admin Camera Access:** Admins can open their live device camera (`navigator.mediaDevices.getUserMedia`) or connect to lab feeds and capture PNG snapshots attached directly to tickets (`POST /tickets/{id}/camera-snapshot`).
- **Built-in AI Model:** `ai_engine.py` uses a local Multinomial Naive Bayes classifier + TF-IDF cosine similarity + workload-aware technician scoring to predict category/priority, estimate resolution time/SLA risk, recommend Technicians, and answer Admin queries (`POST /ai/assistant`).

## 5. Dashboard Metrics
- **Open Ticket Count:** Count of tickets where `status != 'Resolved'` (plus breakdown of `Open`, `Assigned`, `In Progress`, and `Unseen by Admin`).
- **Average Resolution Time:** Mean of `(resolved_at - created_at)` in hours across all `Resolved` tickets with resolution records.
- **Max Time to Resolve:** Both the observed maximum resolution duration across resolved tickets (`max_resolution_hours_observed`) and the SLA policy ceiling (`max_sla_ceiling_hours`, plus per-ticket countdowns and `sla_breached_count`).

## 6. Methods and Decisions
- **Stack:** Python 3.15 standard library (`http.server.ThreadingHTTPServer`, `sqlite3`, `unittest`) + Vanilla HTML/CSS/JS SPA.
- **Validation Approach:** Server-side magic-byte inspection (`PNG`, `JPEG`, `WEBP`, `GIF`) instead of trusting client MIME headers; conditional atomic SQL updates for state transitions.
- **Rejected Alternatives:** External cloud LLM APIs (rejected to guarantee 100% offline/local reliability without API keys); external pip frameworks (avoided so the app boots with zero third-party dependencies).

## 7. Results (Observed Test Suite Output)
Executed command:
`python3.15.exe -m unittest -v tests/test_tracker.py`  
Result: **Ran 15 tests in 1.249s — OK**

| Test | Scenario | Expected Result | Observed Result | Status |
|---|---|---|---|---|
| `test_01` (T1, T16) | Create valid High Hardware ticket | `201`, `Open`, unique ID, `max_resolution_hours=12.0` | `201`, `TKT-*`, `Open`, `12.0h` | PASS |
| `test_02` (T2) | Missing title/category/location | `400` validation error | `400` `"Missing required field(s)"` | PASS |
| `test_03` (T3) | Invalid category (`cafeteria`) | `400`, no ticket created | `400` `"Invalid category"` | PASS |
| `test_04` (T4) | `.exe`, spoofed PNG bytes, >5MB, valid PNG | First 3 return `400`; valid PNG `201` | `400`, `400`, `400`, `201` (`image/png`) | PASS |
| `test_05` (T5) | Duplicate check at `CSE AI Lab - PC-12` | `duplicate_warning: true`, matches `TKT-198` | `200`, `duplicate_warning=True`, `TKT-198` | PASS |
| `test_06` (T6) | Reporter calls Admin assign & views other ticket | `403 Forbidden` on both | `403` and `403` | PASS |
| `test_07` (T7, T8) | Assign to Reporter vs valid Technician | `400` for Reporter; `200` `Assigned` for Tech | `400`, then `200` (`Assigned`) | PASS |
| `test_08` (T9–T11) | Skip `Open->Resolved`; `Assigned->In Progress->Resolved` | Skip `400`, empty note `400`, valid flow `200` | `400`, `200`, `400`, `200` | PASS |
| `test_09` (T12) | Dashboard metrics vs SQLite ground truth | Exact match for open count, avg & max hours | `200`, exact match within 2 decimals | PASS |
| `test_10` (T13) | Request non-existent `TKT-99999` | Safe `404 Not Found` | `404` | PASS |
| `test_11` (T14) | Two Admins assign same `Open` ticket concurrently | One `200`, one `409 Conflict`, 1 history entry | `[200, 409]`, 1 `Assigned` history row | PASS |
| `test_12` (T15) | Admin Seen checkbox & Reporter 403 check | Reporter `403`; Admin toggles `True`/`False` | `403`, `200 (True)`, `200 (False)` | PASS |
| `test_13` (T17) | Admin Camera access & PNG snapshot upload | Non-admins `403`; Admin lists & attaches `201` | `403`, `403`, `200`, `201` | PASS |
| `test_14` (T18) | Built-in AI triage & Q&A assistant | Non-admin `403`; predicts `hardware`, lists `TKT-198` | `403`, `200` (`hardware`), `200` (`TKT-198`) | PASS |
| `test_15` | Static UI, `/health`, multipart photo upload | `200` on UI/health; `201` multipart attachment | `200`, `201` with 1 saved attachment | PASS |

## 8. Limitations and Next Steps
- **Lab CCTV feeds:** Physical RTSP CCTV cameras require a server-side RTSP-to-WebRTC/HLS relay (currently, the browser WebRTC device camera is live while lab feeds use simulated bench telemetry canvases).
- **Notifications:** Add SMTP/webhook notifications when SLA remaining time drops below 25% or when Admin marks a ticket Seen.
- **Session persistence:** Sessions are stored in SQLite with 12-hour expiry; adding CSRF cookies and password reset flows would harden production deployments.

## 9. How to Run
1. Navigate to the project folder:
   ```powershell
   cd C:\Users\Welcome\.gemini\antigravity\scratch\smart-campus-tracker
   ```
2. Start the server (uses Python 3.15 standard library; zero extra installs needed):
   ```powershell
   C:\Users\Welcome\.local\bin\python3.15.exe server.py
   ```
3. Open `http://127.0.0.1:8000` in your browser.
4. Run the automated test suite:
   ```powershell
   C:\Users\Welcome\.local\bin\python3.15.exe -m unittest -v tests/test_tracker.py
   ```

### Demo Credentials
- **Admin:** `admin@campus.edu` / `admin123` (or `opsadmin@campus.edu` / `admin123`)
- **Technician:** `priya@campus.edu` / `demo123` (`karthik@campus.edu`, `suresh@campus.edu`)
- **Reporter:** `aarav@campus.edu` / `demo123` (`meera@campus.edu`)
