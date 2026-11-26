const state = {
  token: localStorage.getItem("sc_token") || "",
  user: null,
  activeTab: "",
  tickets: [],
  technicians: [],
  cameras: [],
  webcamStream: null,
  labFeedTimer: null,
  activeCameraId: "CAM-CSE-AI-01",
  activeCameraMode: "standby", // 'webrtc' | 'lab_feed' | 'standby'
};

const $ = (sel) => document.querySelector(sel);

function toast(msg, type = "info") {
  const el = document.createElement("div");
  el.className = `toast ${type === "error" ? "toast-error" : type === "success" ? "toast-success" : ""}`;
  el.textContent = msg;
  $("#toast-container").appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (state.token) headers.set("Authorization", `Bearer ${state.token}`);
  if (!(options.body instanceof FormData) && options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(path, { ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// --- AUTH ---
async function initSession() {
  if (!state.token) {
    showLogin();
    return;
  }
  try {
    const res = await api("/auth/me");
    state.user = res.user;
    await enterApp();
  } catch {
    state.token = "";
    localStorage.removeItem("sc_token");
    showLogin();
  }
}

function showLogin() {
  stopCameraStreams();
  $("#login-view").classList.remove("hidden");
  $("#app-shell").classList.add("hidden");
}

async function loginWith(email, password) {
  const res = await api("/auth/login", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
  state.token = res.token;
  state.user = res.user;
  localStorage.setItem("sc_token", res.token);
  toast(`Signed in as ${res.user.name}`, "success");
  await enterApp();
}

async function enterApp() {
  $("#login-view").classList.add("hidden");
  $("#app-shell").classList.remove("hidden");
  $("#user-badge").textContent = `${state.user.name} · ${state.user.role.toUpperCase()}`;

  buildRoleNavigation();
  if (state.user.role === "admin") {
    const [techRes] = await Promise.all([api("/users?role=technician")]);
    state.technicians = techRes.users || [];
    $(".admin-only-filter").classList.remove("hidden");
    await switchTab("dashboard");
  } else if (state.user.role === "technician") {
    $(".admin-only-filter").classList.add("hidden");
    await switchTab("tickets");
  } else {
    $(".admin-only-filter").classList.add("hidden");
    $("#t-department").value = state.user.department || "";
    await switchTab("create");
  }
}

function buildRoleNavigation() {
  const nav = $("#role-nav");
  nav.innerHTML = "";
  const tabs = [];
  if (state.user.role === "reporter") {
    tabs.push({ id: "create", label: "New Ticket" });
    tabs.push({ id: "tickets", label: "My Tickets" });
  } else if (state.user.role === "technician") {
    tabs.push({ id: "tickets", label: "My Assigned Tickets" });
  } else if (state.user.role === "admin") {
    tabs.push({ id: "dashboard", label: "Dashboard" });
    tabs.push({ id: "tickets", label: "All Tickets" });
    tabs.push({ id: "ai", label: "AI Assistant" });
    tabs.push({ id: "camera", label: "Camera Inspector" });
    tabs.push({ id: "create", label: "Create Ticket" });
  }

  for (const t of tabs) {
    const btn = document.createElement("button");
    btn.className = "nav-btn";
    btn.dataset.tab = t.id;
    btn.textContent = t.label;
    btn.addEventListener("click", () => switchTab(t.id));
    nav.appendChild(btn);
  }
}

async function switchTab(tabId) {
  state.activeTab = tabId;
  document.querySelectorAll(".nav-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabId);
  });
  ["create", "dashboard", "ai", "camera", "tickets"].forEach((id) => {
    $(`#panel-${id}`).classList.toggle("hidden", id !== tabId);
  });

  if (tabId === "tickets") {
    const headingMap = {
      reporter: ["My Reported Tickets", "Track status, max resolution time, and whether an Admin has seen your issue."],
      technician: ["My Assigned Tickets", "Update work progress, review max resolution limits, and record resolution notes."],
      admin: ["All Campus & Lab Tickets", "Assign technicians, toggle Admin Seen checkboxes, and monitor max resolution times."],
    };
    const [h, sub] = headingMap[state.user.role];
    $("#tickets-heading").textContent = h;
    $("#tickets-sub").textContent = sub;
    await loadTickets();
  } else if (tabId === "dashboard") {
    await loadDashboard();
  } else if (tabId === "ai") {
    await loadAiAssistant("");
  } else if (tabId === "camera") {
    await loadCameraInspector();
  }
}

// --- REPORTER: CREATE & DUPLICATE CHECK ---
async function checkDuplicates() {
  const loc = $("#t-location").value.trim();
  const title = $("#t-title").value.trim();
  const desc = $("#t-description").value.trim();
  const box = $("#duplicate-warning-box");
  if (!loc) {
    box.classList.add("hidden");
    return;
  }
  try {
    const params = new URLSearchParams({ location: loc, title, description: desc });
    const res = await api(`/tickets/duplicate-check?${params}`);
    if (res.duplicate_warning) {
      const items = res.match_details
        .map((m) => `<li><strong>${escapeHtml(m.ticket_id)}</strong>: ${escapeHtml(m.title)} (${escapeHtml(m.location)} · ${m.similarity}% match)</li>`)
        .join("");
      box.innerHTML = `<strong>Duplicate Warning:</strong> ${escapeHtml(res.message)}<ul style="margin:0.4rem 0 0 1.2rem;">${items}</ul>`;
      box.classList.remove("hidden");
    } else {
      box.classList.add("hidden");
    }
  } catch {
    box.classList.add("hidden");
  }
}

async function handleCreateTicket(e) {
  e.preventDefault();
  const fd = new FormData();
  fd.append("title", $("#t-title").value.trim());
  fd.append("category", $("#t-category").value);
  fd.append("priority", $("#t-priority").value);
  fd.append("location", $("#t-location").value.trim());
  fd.append("department", $("#t-department").value.trim());
  fd.append("description", $("#t-description").value.trim());
  const file = $("#t-photo").files[0];
  if (file) fd.append("photo", file);

  try {
    const res = await api("/tickets", { method: "POST", body: fd });
    toast(`Created ${res.ticket_id} (Max resolution time: ${res.max_resolution_hours}h)`, "success");
    if (res.duplicate_warning) {
      toast(`Note: Similar open ticket(s) exist: ${res.matches.join(", ")}`, "info");
    }
    $("#create-ticket-form").reset();
    $("#t-department").value = state.user.department || "";
    $("#photo-preview-wrap").classList.add("hidden");
    $("#duplicate-warning-box").classList.add("hidden");
    await switchTab("tickets");
  } catch (err) {
    toast(err.message, "error");
  }
}

// --- TICKETS TABLE ---
async function loadTickets() {
  const params = new URLSearchParams();
  const q = $("#f-search").value.trim();
  const status = $("#f-status").value;
  const cat = $("#f-category").value;
  const prio = $("#f-priority").value;
  const dept = $("#f-department").value.trim();
  const seen = $("#f-seen").value;
  if (q) params.set("q", q);
  if (status) params.set("status", status);
  if (cat) params.set("category", cat);
  if (prio) params.set("priority", prio);
  if (dept) params.set("department", dept);
  if (seen && state.user.role === "admin") params.set("admin_seen", seen);

  try {
    const res = await api(`/tickets?${params}`);
    state.tickets = res.tickets || [];
    renderTicketsTable();
  } catch (err) {
    toast(err.message, "error");
  }
}

function slaClass(sla, status) {
  if (sla.sla_breached) return "sla-breach";
  if (status !== "Resolved" && sla.remaining_hours <= 3) return "sla-warn";
  return "sla-ok";
}

function renderTicketsTable() {
  const tbody = $("#tickets-tbody");
  if (!state.tickets.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;padding:2rem;">No matching tickets found.</td></tr>`;
    return;
  }

  tbody.innerHTML = state.tickets
    .map((t) => {
      const seenCell =
        state.user.role === "admin"
          ? `<label class="seen-toggle">
               <input type="checkbox" class="admin-seen-cb" data-id="${escapeHtml(t.ticket_id)}" ${t.admin_seen ? "checked" : ""} />
               <span>${t.admin_seen ? "Seen" : "Unseen"}</span>
             </label>`
          : `<span class="seen-pill ${t.admin_seen ? "seen-yes" : "seen-no"}">${t.admin_seen ? "Seen by Admin" : "Pending Admin"}</span>`;

      const assignBtn =
        state.user.role === "admin" && t.status === "Open"
          ? `<button class="btn btn-primary btn-sm quick-open-btn" data-id="${escapeHtml(t.ticket_id)}">Assign / AI</button>`
          : `<button class="btn btn-secondary btn-sm quick-open-btn" data-id="${escapeHtml(t.ticket_id)}">View</button>`;

      return `
        <tr>
          <td><strong>${escapeHtml(t.ticket_id)}</strong></td>
          <td>
            <div><strong>${escapeHtml(t.title)}</strong></div>
            <div class="muted">${escapeHtml(t.location)} · ${escapeHtml(t.department)}</div>
          </td>
          <td>
            <div>${escapeHtml(t.category)}</div>
            <span class="prio prio-${escapeHtml(t.priority)}">${escapeHtml(t.priority)}</span>
          </td>
          <td><span class="status-pill status-${escapeHtml(t.status)}">${escapeHtml(t.status)}</span></td>
          <td>
            <span class="sla-pill ${slaClass(t.sla, t.status)}">${escapeHtml(t.sla.sla_label)}</span>
          </td>
          <td>${seenCell}</td>
          <td>${t.technician_name ? escapeHtml(t.technician_name) : '<span class="muted">Unassigned</span>'}</td>
          <td>${assignBtn}</td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll(".admin-seen-cb").forEach((cb) => {
    cb.addEventListener("change", async (e) => {
      const id = e.target.dataset.id;
      const checked = e.target.checked;
      try {
        await api(`/tickets/${id}/seen`, {
          method: "PATCH",
          body: JSON.stringify({ admin_seen: checked }),
        });
        toast(`${id}: marked as ${checked ? "Seen" : "Unseen"} by Admin`, "success");
        await loadTickets();
      } catch (err) {
        e.target.checked = !checked;
        toast(err.message, "error");
      }
    });
  });

  tbody.querySelectorAll(".quick-open-btn").forEach((btn) => {
    btn.addEventListener("click", () => openTicketModal(btn.dataset.id));
  });
}

// --- TICKET DETAIL MODAL ---
async function openTicketModal(ticketId) {
  try {
    const res = await api(`/tickets/${ticketId}`);
    const t = res.ticket;
    const modal = $("#ticket-modal");
    $("#modal-title").textContent = `${t.ticket_id} — ${t.title}`;
    $("#modal-subtitle").textContent = `Reporter: ${t.reporter_name} · Department: ${t.department} · Created: ${new Date(t.created_at).toLocaleString()}`;

    const body = $("#modal-body");
    const attachmentsHtml = (t.attachments || []).length
      ? `<div class="row-actions">${t.attachments
          .map(
            (a) =>
              `<a href="${escapeHtml(a.url)}?token=${encodeURIComponent(state.token)}" target="_blank">
                <img class="att-thumb" src="${escapeHtml(a.url)}?token=${encodeURIComponent(state.token)}" alt="${escapeHtml(a.file_name)}" />
                <div class="muted">${escapeHtml(a.file_name)} (${escapeHtml(a.source)})</div>
              </a>`
          )
          .join("")}</div>`
      : `<p class="muted">No photo attachments.</p>`;

    const historyHtml = (t.history || [])
      .map(
        (h) => `
          <div class="timeline-item">
            <strong>${escapeHtml(h.old_status || "NEW")} &rarr; ${escapeHtml(h.new_status)}</strong>
            <span class="muted"> by ${escapeHtml(h.changed_by_name || h.changed_by)} (${new Date(h.changed_at).toLocaleString()})</span>
            <div>${escapeHtml(h.note)}</div>
          </div>
        `
      )
      .join("");

    let roleActionsHtml = "";

    if (state.user.role === "admin") {
      const ai = t.ai_analysis;
      const topTech = ai?.top_recommendation;
      const techOpts = state.technicians
        .map(
          (tech) =>
            `<option value="${escapeHtml(tech.user_id)}" ${topTech && topTech.user_id === tech.user_id ? "selected" : ""}>${escapeHtml(tech.name)} (${escapeHtml(tech.department)})</option>`
        )
        .join("");

      roleActionsHtml += `
        <div class="card stack-sm" style="background:var(--bg);">
          <div class="row-actions" style="justify-content:space-between;">
            <label class="seen-toggle">
              <input type="checkbox" id="modal-seen-cb" ${t.admin_seen ? "checked" : ""} />
              <strong>Admin Seen Issue</strong>
            </label>
            <button type="button" id="modal-open-cam-btn" class="btn btn-secondary btn-sm">Inspect via Admin Camera</button>
          </div>
          ${
            ai
              ? `<div class="ai-answer-box">
                   <strong>AI Triage Insight:</strong>
                   Category guess: <strong>${escapeHtml(ai.category_analysis.predicted_category)}</strong> (${ai.category_analysis.confidence}%) ·
                   Est. fix: <strong>${ai.resolution_estimate.estimated_hours}h</strong> (SLA risk: ${escapeHtml(ai.resolution_estimate.sla_risk)})
                   ${topTech ? `<br/>Recommended Tech: <strong>${escapeHtml(topTech.name)}</strong> (${topTech.match_score}% — ${escapeHtml(topTech.reason)})` : ""}
                   ${ai.warnings.length ? `<ul style="margin:0.4rem 0 0 1.2rem;">${ai.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join("")}</ul>` : ""}
                 </div>`
              : ""
          }
          ${
            t.status === "Open"
              ? `<div class="row-actions">
                   <select id="modal-assign-tech">${techOpts}</select>
                   <button type="button" id="modal-assign-btn" class="btn btn-primary">Assign Technician</button>
                 </div>`
              : ""
          }
          ${
            t.status === "Assigned" || t.status === "In Progress"
              ? `<div class="row-actions">
                   <input id="modal-return-reason" placeholder="Reason for returning ticket to Open..." />
                   <button type="button" id="modal-return-btn" class="btn btn-danger btn-sm">Return to Open</button>
                 </div>`
              : ""
          }
        </div>
      `;
    }

    if (state.user.role === "technician") {
      if (t.status === "Assigned") {
        roleActionsHtml += `
          <div class="row-actions">
            <button type="button" id="modal-start-work-btn" class="btn btn-primary">Start Work (Move to In Progress)</button>
          </div>
        `;
      } else if (t.status === "In Progress") {
        roleActionsHtml += `
          <div class="card stack-sm" style="background:var(--bg);">
            <div class="field">
              <label for="modal-progress-note">Progress Note (Optional)</label>
              <div class="row-actions">
                <input id="modal-progress-note" placeholder="e.g. Ordered replacement power cable..." />
                <button type="button" id="modal-add-note-btn" class="btn btn-secondary btn-sm">Save Note</button>
              </div>
            </div>
            <div class="field">
              <label for="modal-res-note">Resolution Note (Required to Resolve) *</label>
              <textarea id="modal-res-note" rows="2" placeholder="Describe root cause and fix performed..."></textarea>
            </div>
            <button type="button" id="modal-resolve-btn" class="btn btn-success">Mark Ticket Resolved</button>
          </div>
        `;
      }
    }

    body.innerHTML = `
      <div class="row-actions">
        <span class="status-pill status-${escapeHtml(t.status)}">${escapeHtml(t.status)}</span>
        <span class="prio prio-${escapeHtml(t.priority)}">${escapeHtml(t.priority)}</span>
        <span class="sla-pill ${slaClass(t.sla, t.status)}">Max Time: ${t.sla.max_resolution_hours}h · ${escapeHtml(t.sla.sla_label)}</span>
        <span class="seen-pill ${t.admin_seen ? "seen-yes" : "seen-no"}">${t.admin_seen ? "Seen by Admin" : "Not Seen by Admin Yet"}</span>
      </div>
      <div>
        <strong>Location:</strong> ${escapeHtml(t.location)} &nbsp;|&nbsp;
        <strong>Category:</strong> ${escapeHtml(t.category)} &nbsp;|&nbsp;
        <strong>Assignee:</strong> ${escapeHtml(t.technician_name || "Unassigned")}
      </div>
      <div class="card" style="background:var(--bg);">
        <strong>Description</strong>
        <p style="margin:0.35rem 0 0;">${escapeHtml(t.description)}</p>
      </div>
      ${
        t.resolution
          ? `<div class="card" style="background:rgba(34,197,94,0.08);border-color:rgba(34,197,94,0.35);">
               <strong>Resolution (${new Date(t.resolution.resolved_at).toLocaleString()})</strong>
               <p style="margin:0.3rem 0 0;">${escapeHtml(t.resolution.resolution_note)}</p>
             </div>`
          : ""
      }
      ${roleActionsHtml}
      <div>
        <strong>Attachments &amp; Camera Snapshots</strong>
        ${attachmentsHtml}
      </div>
      <div>
        <strong>Ticket History</strong>
        <div class="stack-sm" style="margin-top:0.4rem;">${historyHtml}</div>
      </div>
    `;

    modal.classList.remove("hidden");

    // Wire modal handlers
    $("#modal-seen-cb")?.addEventListener("change", async (e) => {
      try {
        await api(`/tickets/${t.ticket_id}/seen`, {
          method: "PATCH",
          body: JSON.stringify({ admin_seen: e.target.checked }),
        });
        toast(`Updated Admin Seen for ${t.ticket_id}`, "success");
        await openTicketModal(t.ticket_id);
        if (state.activeTab === "tickets") await loadTickets();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#modal-open-cam-btn")?.addEventListener("click", async () => {
      modal.classList.add("hidden");
      await switchTab("camera");
      $("#cam-ticket-select").value = t.ticket_id;
    });

    $("#modal-assign-btn")?.addEventListener("click", async () => {
      const techId = $("#modal-assign-tech").value;
      try {
        await api(`/tickets/${t.ticket_id}/assign`, {
          method: "PATCH",
          body: JSON.stringify({ technician_id: techId }),
        });
        toast(`Assigned ${t.ticket_id} successfully`, "success");
        await openTicketModal(t.ticket_id);
        if (state.activeTab === "tickets") await loadTickets();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#modal-return-btn")?.addEventListener("click", async () => {
      const reason = $("#modal-return-reason").value.trim();
      if (!reason) return toast("Please enter a reason to return ticket to Open.", "error");
      try {
        await api(`/tickets/${t.ticket_id}/status`, {
          method: "PATCH",
          body: JSON.stringify({ status: "Open", reason }),
        });
        toast(`Returned ${t.ticket_id} to Open`, "success");
        await openTicketModal(t.ticket_id);
        if (state.activeTab === "tickets") await loadTickets();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#modal-start-work-btn")?.addEventListener("click", async () => {
      try {
        await api(`/tickets/${t.ticket_id}/status`, {
          method: "PATCH",
          body: JSON.stringify({ status: "In Progress", note: "Technician started work" }),
        });
        toast(`${t.ticket_id} moved to In Progress`, "success");
        await openTicketModal(t.ticket_id);
        await loadTickets();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#modal-add-note-btn")?.addEventListener("click", async () => {
      const note = $("#modal-progress-note").value.trim();
      if (!note) return toast("Enter a progress note first.", "error");
      try {
        await api(`/tickets/${t.ticket_id}/status`, {
          method: "PATCH",
          body: JSON.stringify({ status: "In Progress", note }),
        });
        toast("Progress note recorded", "success");
        await openTicketModal(t.ticket_id);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#modal-resolve-btn")?.addEventListener("click", async () => {
      const resolution_note = $("#modal-res-note").value.trim();
      if (!resolution_note) return toast("Resolution note is required.", "error");
      try {
        await api(`/tickets/${t.ticket_id}/status`, {
          method: "PATCH",
          body: JSON.stringify({ status: "Resolved", resolution_note }),
        });
        toast(`${t.ticket_id} marked Resolved!`, "success");
        await openTicketModal(t.ticket_id);
        await loadTickets();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  } catch (err) {
    toast(err.message, "error");
  }
}

// --- ADMIN DASHBOARD ---
async function loadDashboard() {
  try {
    const m = await api("/dashboard/metrics");
    $("#kpi-grid").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Open Active Tickets</div>
        <div class="kpi-value">${m.open_ticket_count}</div>
        <div class="kpi-foot">Open: ${m.status_counts.Open} · Assigned: ${m.status_counts.Assigned} · In Progress: ${m.status_counts["In Progress"]}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Unseen by Admin</div>
        <div class="kpi-value" style="color:${m.unseen_active_count > 0 ? "var(--warning)" : "var(--success)"}">${m.unseen_active_count}</div>
        <div class="kpi-foot">Active issues awaiting Admin Seen checkbox</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Avg Resolution Time</div>
        <div class="kpi-value">${m.average_resolution_hours}h</div>
        <div class="kpi-foot">Across ${m.resolved_ticket_count} resolved ticket(s)</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Max Time to Resolve</div>
        <div class="kpi-value">${m.max_resolution_hours_observed}h</div>
        <div class="kpi-foot">Observed max · Policy ceiling: ${m.max_sla_ceiling_hours}h · Breaches: ${m.sla_breached_count}</div>
      </div>
    `;

    $("#workload-list").innerHTML = (m.technician_workload || [])
      .map(
        (w) => `
          <div class="mini-card">
            <div>
              <strong>${escapeHtml(w.name)}</strong>
              <div class="muted">${escapeHtml(w.department)}</div>
            </div>
            <div>
              <span class="status-pill status-Assigned">Assigned: ${w.assigned}</span>
              <span class="status-pill status-In Progress">In Progress: ${w.in_progress}</span>
              <span class="status-pill status-Resolved">Resolved: ${w.resolved_total}</span>
            </div>
          </div>
        `
      )
      .join("");

    const catHtml = Object.entries(m.by_category || {})
      .map(([k, v]) => `<span class="chip">${escapeHtml(k)}: ${v}</span>`)
      .join("");
    const prioHtml = Object.entries(m.by_priority || {})
      .map(([k, v]) => `<span class="prio prio-${escapeHtml(k)}">${escapeHtml(k)}: ${v}</span>`)
      .join("");
    $("#breakdown-box").innerHTML = `
      <div><strong>By Category</strong><div class="row-actions" style="margin-top:0.4rem;">${catHtml}</div></div>
      <div><strong>By Priority (Max Time Policy)</strong><div class="row-actions" style="margin-top:0.4rem;">${prioHtml}</div></div>
    `;
  } catch (err) {
    toast(err.message, "error");
  }
}

// --- ADMIN AI ASSISTANT ---
async function loadAiAssistant(query) {
  try {
    const res = await api("/ai/assistant", {
      method: "POST",
      body: JSON.stringify({ query }),
    });
    $("#ai-answer-box").textContent = res.answer;

    $("#ai-triage-queue").innerHTML = res.triage_queue.length
      ? res.triage_queue
          .map((item) => {
            const tech = item.suggested_technician;
            return `
              <div class="mini-card">
                <div>
                  <strong>${escapeHtml(item.ticket_id)}</strong>: ${escapeHtml(item.title)}
                  <div class="muted">${escapeHtml(item.location)} · Max ${item.max_resolution_hours}h · ${item.admin_seen ? "Seen" : "Unseen"}</div>
                  ${tech ? `<div style="font-size:0.82rem;color:var(--purple);">AI Pick: <strong>${escapeHtml(tech.name)}</strong> (${tech.match_score}% — ${escapeHtml(tech.reason)})</div>` : ""}
                </div>
                ${
                  tech
                    ? `<button class="btn btn-primary btn-sm ai-assign-btn" data-ticket="${escapeHtml(item.ticket_id)}" data-tech="${escapeHtml(tech.user_id)}">AI Assign</button>`
                    : ""
                }
              </div>
            `;
          })
          .join("")
      : `<p class="muted">No unassigned Open tickets in the queue.</p>`;

    $("#ai-sla-alerts").innerHTML = res.sla_alerts.length
      ? res.sla_alerts
          .map(
            (a) => `
              <div class="mini-card">
                <div>
                  <strong>${escapeHtml(a.ticket_id)}</strong> [${escapeHtml(a.priority)}]
                  <div class="muted">${escapeHtml(a.title)}</div>
                </div>
                <span class="sla-pill ${a.sla_breached ? "sla-breach" : "sla-warn"}">${escapeHtml(a.sla_label)}</span>
              </div>
            `
          )
          .join("")
      : `<p class="muted">All active tickets are comfortably within their max resolution time.</p>`;

    document.querySelectorAll(".ai-assign-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/tickets/${btn.dataset.ticket}/assign`, {
            method: "PATCH",
            body: JSON.stringify({ technician_id: btn.dataset.tech, note: "Assigned via Campus AI recommendation" }),
          });
          toast(`AI assigned ${btn.dataset.ticket}`, "success");
          await loadAiAssistant($("#ai-query-input").value.trim());
        } catch (err) {
          toast(err.message, "error");
        }
      });
    });
  } catch (err) {
    toast(err.message, "error");
  }
}

// --- ADMIN CAMERA INSPECTOR ---
async function loadCameraInspector() {
  try {
    const [camRes, tRes] = await Promise.all([api("/cameras"), api("/tickets")]);
    state.cameras = camRes.cameras || [];

    const camSel = $("#cam-select");
    camSel.innerHTML = state.cameras
      .map((c) => `<option value="${escapeHtml(c.camera_id)}">${escapeHtml(c.name)} (${escapeHtml(c.location)})</option>`)
      .join("");

    const tickSel = $("#cam-ticket-select");
    const allTickets = tRes.tickets || [];
    tickSel.innerHTML = allTickets.length
      ? allTickets.map((t) => `<option value="${escapeHtml(t.ticket_id)}">${escapeHtml(t.ticket_id)} — ${escapeHtml(t.title)}</option>`).join("")
      : `<option value="">No tickets available</option>`;

    renderCameraLogs(camRes.audit_logs || []);
    if (state.activeCameraMode === "standby") {
      drawStandbyFrame("Select 'Open Live Device Camera' or 'Connect Lab Feed'");
    }
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderCameraLogs(logs) {
  $("#cam-audit-list").innerHTML = logs.length
    ? logs
        .map(
          (l) => `
            <div class="mini-card">
              <div>
                <strong>${escapeHtml(l.camera_id)}</strong> · ${escapeHtml(l.action)} ${l.ticket_id ? `(${escapeHtml(l.ticket_id)})` : ""}
                <div class="muted">${escapeHtml(l.admin_name || l.admin_id)} · ${new Date(l.logged_at).toLocaleString()}</div>
                ${l.note ? `<div style="font-size:0.82rem;">${escapeHtml(l.note)}</div>` : ""}
              </div>
            </div>
          `
        )
        .join("")
    : `<p class="muted">No camera inspections logged yet.</p>`;
}

function stopCameraStreams() {
  if (state.webcamStream) {
    state.webcamStream.getTracks().forEach((tr) => tr.stop());
    state.webcamStream = null;
  }
  if (state.labFeedTimer) {
    clearInterval(state.labFeedTimer);
    state.labFeedTimer = null;
  }
  state.activeCameraMode = "standby";
  const vid = $("#live-video");
  const cvs = $("#lab-feed-canvas");
  if (vid) vid.classList.add("hidden");
  if (cvs) cvs.classList.remove("hidden");
  const badge = $("#cam-overlay-badge");
  if (badge) badge.textContent = "STANDBY";
}

function drawStandbyFrame(text) {
  const cvs = $("#lab-feed-canvas");
  const ctx = cvs.getContext("2d");
  ctx.fillStyle = "#020617";
  ctx.fillRect(0, 0, cvs.width, cvs.height);
  ctx.strokeStyle = "#1e293b";
  for (let x = 0; x < cvs.width; x += 40) {
    ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, cvs.height); ctx.stroke();
  }
  for (let y = 0; y < cvs.height; y += 40) {
    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(cvs.width, y); ctx.stroke();
  }
  ctx.fillStyle = "#94a3b8";
  ctx.font = "600 18px Segoe UI";
  ctx.textAlign = "center";
  ctx.fillText(text, cvs.width / 2, cvs.height / 2);
}

async function openDeviceWebcam() {
  stopCameraStreams();
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    toast("Browser camera API unavailable; use 'Connect Lab Feed' instead.", "error");
    return;
  }
  try {
    state.webcamStream = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
    const vid = $("#live-video");
    vid.srcObject = state.webcamStream;
    vid.classList.remove("hidden");
    $("#lab-feed-canvas").classList.add("hidden");
    state.activeCameraMode = "webrtc";
    state.activeCameraId = "CAM-DEVICE-LOCAL";
    $("#cam-overlay-badge").textContent = "LIVE WEBRTC CAMERA";
    $("#cam-status-text").textContent = "Device camera active. Capture a snapshot anytime to attach to the selected ticket.";
    await api("/cameras/access-log", {
      method: "POST",
      body: JSON.stringify({
        camera_id: "CAM-DEVICE-LOCAL",
        ticket_id: $("#cam-ticket-select").value || null,
        action: "open_webrtc_camera",
        note: "Admin opened live device camera",
      }),
    });
    await loadCameraInspector();
  } catch (err) {
    toast(`Camera access denied or unavailable: ${err.message}`, "error");
  }
}

async function connectLabFeed() {
  stopCameraStreams();
  const camId = $("#cam-select").value;
  const camObj = state.cameras.find((c) => c.camera_id === camId) || { name: camId, location: "Campus Lab" };
  state.activeCameraId = camId;
  state.activeCameraMode = "lab_feed";
  $("#live-video").classList.add("hidden");
  $("#lab-feed-canvas").classList.remove("hidden");
  $("#cam-overlay-badge").textContent = `LIVE FEED · ${camId}`;
  $("#cam-status-text").textContent = `Connected to ${camObj.name} (${camObj.location}).`;

  let frame = 0;
  const renderFrame = () => {
    const cvs = $("#lab-feed-canvas");
    const ctx = cvs.getContext("2d");
    frame += 1;
    ctx.fillStyle = "#09111f";
    ctx.fillRect(0, 0, cvs.width, cvs.height);

    // Simulated lab workstation benches & telemetry overlay
    ctx.strokeStyle = "#1e3a5f";
    ctx.lineWidth = 2;
    for (let i = 0; i < 4; i++) {
      const bx = 55 + i * 165;
      ctx.strokeRect(bx, 110, 130, 95);
      ctx.fillStyle = i === 2 ? "#7f1d1d" : "#0f2942";
      ctx.fillRect(bx + 10, 120, 110, 60);
      ctx.fillStyle = i === 2 ? "#fca5a5" : "#38bdf8";
      ctx.font = "600 12px monospace";
      ctx.textAlign = "left";
      ctx.fillText(`PC-${10 + i} ${i === 2 ? "[FAULT]" : "[OK]"}`, bx + 14, 155);
    }

    // Subtle scanline
    const sy = (frame * 6) % cvs.height;
    ctx.fillStyle = "rgba(56, 189, 248, 0.14)";
    ctx.fillRect(0, sy, cvs.width, 3);

    // HUD Header
    ctx.fillStyle = "#e2e8f0";
    ctx.font = "bold 15px monospace";
    ctx.fillText(`${camObj.name} | ${camObj.location}`, 20, 34);
    ctx.fillStyle = "#4ade80";
    ctx.fillText(`REC ● ${new Date().toLocaleTimeString()}`, 20, 58);
  };

  renderFrame();
  state.labFeedTimer = setInterval(renderFrame, 120);

  try {
    await api("/cameras/access-log", {
      method: "POST",
      body: JSON.stringify({
        camera_id: camId,
        ticket_id: $("#cam-ticket-select").value || null,
        action: "connect_lab_feed",
        note: `Admin inspected ${camObj.name}`,
      }),
    });
    const camRes = await api("/cameras");
    renderCameraLogs(camRes.audit_logs || []);
  } catch (err) {
    toast(err.message, "error");
  }
}

async function captureAndAttachSnapshot() {
  const ticketId = $("#cam-ticket-select").value;
  if (!ticketId) return toast("Select a ticket first to attach the snapshot.", "error");
  if (state.activeCameraMode === "standby") {
    return toast("Open the device camera or connect a lab feed before capturing.", "error");
  }

  const cvs = $("#lab-feed-canvas");
  if (state.activeCameraMode === "webrtc") {
    const vid = $("#live-video");
    const ctx = cvs.getContext("2d");
    cvs.width = vid.videoWidth || 640;
    cvs.height = vid.videoHeight || 360;
    ctx.drawImage(vid, 0, 0, cvs.width, cvs.height);
  }

  const dataUrl = cvs.toDataURL("image/png");
  try {
    await api(`/tickets/${ticketId}/camera-snapshot`, {
      method: "POST",
      body: JSON.stringify({
        camera_id: state.activeCameraId,
        image_base64: dataUrl,
        file_name: `cam_${state.activeCameraId.toLowerCase()}.png`,
        note: `Admin camera snapshot captured from ${state.activeCameraId}`,
      }),
    });
    toast(`Camera snapshot attached to ${ticketId}!`, "success");
    const camRes = await api("/cameras");
    renderCameraLogs(camRes.audit_logs || []);
  } catch (err) {
    toast(err.message, "error");
  }
}

// --- EVENT WIRING ---
document.addEventListener("DOMContentLoaded", () => {
  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await loginWith($("#login-email").value.trim(), $("#login-password").value);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  document.querySelectorAll(".demo-pill").forEach((btn) => {
    btn.addEventListener("click", async () => {
      $("#login-email").value = btn.dataset.email;
      $("#login-password").value = btn.dataset.pass;
      try {
        await loginWith(btn.dataset.email, btn.dataset.pass);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  $("#logout-btn").addEventListener("click", async () => {
    try { await api("/auth/logout", { method: "POST" }); } catch {}
    state.token = "";
    state.user = null;
    localStorage.removeItem("sc_token");
    showLogin();
  });

  $("#create-ticket-form").addEventListener("submit", handleCreateTicket);
  $("#check-dup-btn").addEventListener("click", checkDuplicates);
  $("#t-location").addEventListener("blur", checkDuplicates);

  $("#t-photo").addEventListener("change", (e) => {
    const file = e.target.files[0];
    const wrap = $("#photo-preview-wrap");
    if (!file) {
      wrap.classList.add("hidden");
      return;
    }
    const url = URL.createObjectURL(file);
    wrap.innerHTML = `<img src="${url}" alt="Preview" /><div class="muted">${escapeHtml(file.name)} (${Math.round(file.size / 1024)} KB)</div>`;
    wrap.classList.remove("hidden");
  });

  $("#apply-filters-btn").addEventListener("click", loadTickets);
  $("#refresh-tickets-btn").addEventListener("click", loadTickets);
  $("#refresh-dashboard-btn").addEventListener("click", loadDashboard);
  $("#refresh-ai-btn").addEventListener("click", () => loadAiAssistant($("#ai-query-input").value.trim()));

  $("#ai-chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    loadAiAssistant($("#ai-query-input").value.trim());
  });

  document.querySelectorAll(".ai-prompt-chip").forEach((c) => {
    c.addEventListener("click", () => {
      $("#ai-query-input").value = c.dataset.q;
      loadAiAssistant(c.dataset.q);
    });
  });

  $("#start-webcam-btn").addEventListener("click", openDeviceWebcam);
  $("#start-lab-feed-btn").addEventListener("click", connectLabFeed);
  $("#stop-cam-btn").addEventListener("click", () => {
    stopCameraStreams();
    drawStandbyFrame("Camera stopped");
    $("#cam-status-text").textContent = "Camera stream stopped.";
  });
  $("#capture-snap-btn").addEventListener("click", captureAndAttachSnapshot);

  $("#modal-close-btn").addEventListener("click", () => $("#ticket-modal").classList.add("hidden"));
  $("#modal-backdrop").addEventListener("click", () => $("#ticket-modal").classList.add("hidden"));

  initSession();
});
