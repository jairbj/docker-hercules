const hercOutput = document.getElementById("herc-output");
const hercForm = document.getElementById("herc-form");
const hercInput = document.getElementById("herc-input");
const tnForm = document.getElementById("tn-form");
const tnInput = document.getElementById("tn-input");
const tnClear = document.getElementById("tn-clear");
const screenEl = document.getElementById("screen");
const statusEl = document.getElementById("status");
const tnMeta = document.getElementById("tn-meta");
const pfKeys = document.getElementById("pf-keys");

let hercGeneration = -1;
let stickToBottom = true;

function showTab(name) {
  document.querySelectorAll(".tab").forEach((t) => {
    const on = t.dataset.tab === name;
    t.classList.toggle("active", on);
    t.setAttribute("aria-selected", on ? "true" : "false");
  });
  document.querySelectorAll(".panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `panel-${name}`);
  });
  if (name === "tn3270") tnInput.focus();
  else hercInput.focus();
}

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    location.hash = tab.dataset.tab;
    showTab(tab.dataset.tab);
  });
});

if (location.hash === "#tn3270") showTab("tn3270");

hercOutput.addEventListener("scroll", () => {
  stickToBottom = hercOutput.scrollTop + hercOutput.clientHeight >= hercOutput.scrollHeight - 24;
});

hercForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const command = hercInput.value;
  if (!command.trim()) return;
  hercInput.value = "";
  await postJson("/api/hercules/command", { command });
});

tnForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const command = tnInput.value;
  tnInput.value = "";
  await postJson("/api/3270/command", { command, enter: true });
});

tnClear.addEventListener("click", async () => {
  await postJson("/api/3270/command", { aid: "Clear" });
});

for (let i = 1; i <= 12; i += 1) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = `PF${i}`;
  btn.addEventListener("click", () => postJson("/api/3270/command", { aid: `PF${i}` }));
  pfKeys.appendChild(btn);
}

screenEl.addEventListener("click", async (event) => {
  const cell = event.target.closest("[data-row]");
  if (!cell) return;
  await postJson("/api/3270/command", {
    row: Number(cell.dataset.row),
    col: Number(cell.dataset.col),
  });
});

async function postJson(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok || data.ok === false) {
    statusEl.textContent = data.error || `Request failed (${res.status})`;
  }
  return data;
}

async function pollHercules() {
  try {
    const res = await fetch("/api/hercules/output");
    const data = await res.json();
    if (typeof data.generation === "number" && data.generation !== hercGeneration) {
      hercOutput.textContent = data.output || data.text || "";
      hercGeneration = data.generation;
      if (stickToBottom) hercOutput.scrollTop = hercOutput.scrollHeight;
    }
  } catch (err) {
    statusEl.textContent = `Hercules console poll failed: ${err}`;
  }
}

function renderScreen(screen) {
  const cursor = screen.cursor || { row: 0, col: 0 };
  const rows = screen.cells || [];
  const html = rows.map((row, r) => {
    const cells = row.map((cell, c) => {
      const classes = ["ch"];
      if (cell.protected) classes.push("prot");
      if (cell.intensified) classes.push("hi");
      if (cursor.row === r && cursor.col === c) classes.push("cur");
      const ch = cell.ch === " " ? "&nbsp;" : escapeHtml(cell.ch);
      return `<span class="${classes.join(" ")}" data-row="${r}" data-col="${c}">${ch}</span>`;
    }).join("");
    return `<span class="row">${cells}</span>`;
  }).join("");
  screenEl.innerHTML = html;
}

function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

async function poll3270() {
  try {
    const res = await fetch("/api/3270/screen");
    const data = await res.json();
    const state = data.connected ? (data.negotiated ? "connected" : "negotiating") : "disconnected";
    tnMeta.textContent = `Device ${data.device} on port ${data.port}: ${state}. Session stays connected if this page is closed.`;
    if (data.screen) renderScreen(data.screen);
  } catch (err) {
    tnMeta.textContent = `3270 poll failed: ${err}`;
  }
}

async function pollStatus() {
  try {
    const res = await fetch("/api/status");
    const data = await res.json();
    const h = data.hercules.running ? "Hercules running" : "Hercules stopped";
    const t = data.tn3270.connected ? `3270 ${data.tn3270.device} connected` : "3270 disconnected";
    statusEl.textContent = `${h} · ${t}`;
  } catch (err) {
    statusEl.textContent = `Status unavailable: ${err}`;
  }
}

async function tick() {
  await Promise.all([pollHercules(), poll3270(), pollStatus()]);
}

hercInput.focus();
tick();
setInterval(tick, 300);
