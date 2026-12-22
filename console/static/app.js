const hercOutput = document.getElementById("herc-output");
const hercForm = document.getElementById("herc-form");
const hercInput = document.getElementById("herc-input");
const hercMeta = document.getElementById("herc-meta");
const tnForm = document.getElementById("tn-form");
const tnInput = document.getElementById("tn-input");
const tnClear = document.getElementById("tn-clear");
const screenEl = document.getElementById("screen");
const statusEl = document.getElementById("status");
const tnMeta = document.getElementById("tn-meta");
const pfKeys = document.getElementById("pf-keys");

let hercGeneration = -1;
let tnGeneration = -1;
let screenCols = 80;
let stickToBottom = true;

const COLOR_CLASS = {
  green: "fg-green",
  blue: "fg-blue",
  red: "fg-red",
  pink: "fg-pink",
  turquoise: "fg-turquoise",
  yellow: "fg-yellow",
  white: "fg-white",
  black: "fg-black",
  orange: "fg-orange",
  purple: "fg-purple",
};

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
  apply3270(await postJson("/api/3270/command", { command, enter: true }));
});

tnClear.addEventListener("click", async () => {
  apply3270(await postJson("/api/3270/command", { aid: "Clear" }));
});

for (let i = 1; i <= 12; i += 1) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = `PF${i}`;
  btn.addEventListener("click", async () => {
    apply3270(await postJson("/api/3270/command", { aid: `PF${i}` }));
  });
  pfKeys.appendChild(btn);
}

screenEl.addEventListener("click", async (event) => {
  const row = event.target.closest(".row");
  if (!row) return;
  const rows = [...screenEl.querySelectorAll(".row")];
  const r = rows.indexOf(row);
  const rect = row.getBoundingClientRect();
  const width = rect.width / (screenCols || 80);
  let c = Math.floor((event.clientX - rect.left) / Math.max(width, 1));
  c = Math.max(0, Math.min((screenCols || 80) - 1, c));
  apply3270(await postJson("/api/3270/command", { row: r, col: c }));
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

function apply3270(data) {
  if (data && data.screen && data.screen.cells && !data.unchanged) renderScreen(data.screen);
  return data;
}

function collapseHercules(text) {
  const order = [];
  const counts = new Map();
  const first = new Map();
  for (const line of String(text || "").split("\n")) {
    if (!line) continue;
    const body = line
      .replace(/^(?:\d{4}-\d{2}-\d{2}[ T])?\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+/, "")
      .replace(/\s+\(repeated \d+ times\)$/, "");
    if (/^HHC\d{5}[IWEASD] repeated \d+ times$/.test(body)) continue;
    if (!counts.has(body)) {
      order.push(body);
      counts.set(body, 1);
      first.set(body, line.replace(/\s+\(repeated \d+ times\)$/, ""));
    } else {
      counts.set(body, counts.get(body) + 1);
    }
  }
  return order.map((body) => {
    const count = counts.get(body);
    const line = first.get(body);
    return count > 1 ? `${line}  (repeated ${count} times)` : line;
  }).join("\n");
}

let hercCollapsed = "";

async function pollHercules() {
  try {
    const res = await fetch(`/api/hercules/output?generation=${hercGeneration}`);
    const data = await res.json();
    if (data.log_path) hercMeta.textContent = `Following ${data.log_path}. Commands still go to the Hercules process.`;
    if (data.unchanged || data.generation === hercGeneration) return;
    if (typeof data.generation === "number") {
      const collapsed = collapseHercules(data.output || data.text || "");
      hercGeneration = data.generation;
      if (collapsed === hercCollapsed) return;
      hercCollapsed = collapsed;
      hercOutput.textContent = collapsed;
      if (stickToBottom) hercOutput.scrollTop = hercOutput.scrollHeight;
    }
  } catch (err) {
    statusEl.textContent = `Hercules console poll failed: ${err}`;
  }
}

function cellClass(cell, cursor) {
  const classes = ["ch", COLOR_CLASS[cell.color] || "fg-green"];
  if (cell.intensified) classes.push("hi");
  if (cell.highlight === "reverse") classes.push("rev");
  if (cell.highlight === "underscore") classes.push("ul");
  if (cell.highlight === "blink") classes.push("blink");
  if (cursor) classes.push("cur");
  return classes.join(" ");
}

function renderScreen(screen) {
  if (!screen || !screen.cells) return;
  if (screen.generation === tnGeneration && screenEl.childElementCount) return;
  tnGeneration = typeof screen.generation === "number" ? screen.generation : tnGeneration;
  screenCols = screen.cols || screenCols;
  const cursor = screen.cursor || { row: 0, col: 0 };
  const html = [];
  screen.cells.forEach((row, r) => {
    html.push('<span class="row">');
    let runClass = "";
    let runText = "";
    const flush = () => {
      if (!runText) return;
      html.push(`<span class="${runClass}">${runText}</span>`);
      runText = "";
    };
    row.forEach((cell, c) => {
      const cls = cellClass(cell, cursor.row === r && cursor.col === c);
      const ch = !cell.ch || cell.ch === " " ? "&nbsp;" : escapeHtml(cell.ch);
      if (cls !== runClass) {
        flush();
        runClass = cls;
      }
      runText += ch;
    });
    flush();
    html.push("</span>");
  });
  screenEl.innerHTML = html.join("");
}

function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

async function poll3270() {
  try {
    const res = await fetch(`/api/3270/screen?generation=${tnGeneration}`);
    const data = await res.json();
    const state = data.connected ? (data.negotiated ? "connected" : "negotiating") : "disconnected";
    tnMeta.textContent = `Device ${data.device} on port ${data.port}: ${state}. Session stays connected if this page is closed.`;
    const tnTab = document.querySelector('.tab[data-tab="tn3270"]');
    if (tnTab && data.device) tnTab.textContent = `3270 console (${data.device})`;
    if (!data.unchanged && data.screen) renderScreen(data.screen);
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
