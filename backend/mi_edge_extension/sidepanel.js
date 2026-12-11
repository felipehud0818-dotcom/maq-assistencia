/* global MI_SERVER, chrome, vaultSave, vaultUnlock, vaultOpenEntries, hostOf */
const $ = (id) => document.getElementById(id);
const show = (id, on) => $(id).classList.toggle("hidden", !on);
const send = (msg) => chrome.runtime.sendMessage(msg);
const STATUS = { running: "Executando", paused: "Pausada", done: "Concluída", stopped: "Interrompida", error: "Erro" };
let queued = null;
let current = null;

async function api(path, body, method = "POST") {
  const { token } = await chrome.storage.local.get({ token: "" });
  const r = await fetch(`${MI_SERVER}/api${path}`, {
    method, headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: method === "GET" ? undefined : JSON.stringify(body || {}),
  });
  const d = await r.json().catch(() => ({}));
  if (r.status === 401) { await chrome.storage.local.remove("token"); boot(); }
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : `Erro ${r.status}`);
  return d;
}

// Permissão por site (mínima): pedida no clique do usuário, só para o domínio da tarefa.
async function grant(domains) {
  const origins = [...new Set(domains.filter(Boolean))].flatMap((d) => [`https://${d}/*`, `https://*.${d}/*`]);
  if (!origins.length) return true;
  return chrome.permissions.request({ origins });
}

function render(task) {
  current = task;
  const has = !!task;
  show("taskBox", has);
  show("newTask", !has || ["done", "stopped", "error"].includes(task.status));
  if (!has) return;
  $("taskTitle").textContent = task.text.slice(0, 80);
  $("status").textContent = STATUS[task.status] || task.status;
  $("log").innerHTML = "";
  task.log.forEach((l) => { const d = document.createElement("div"); d.className = l.kind; d.textContent = l.text; $("log").appendChild(d); });
  $("log").scrollTop = 1e9;
  const p = task.pending;
  show("approval", !!p);
  if (p) {
    const extra = { sensivel: " (ação sensível)", credencial: " (usar login salvo do cofre)", fora_do_dominio: " (site ainda não autorizado)" }[p.risk] || "";
    $("approvalText").textContent = `${p.description}${extra}`;
    $("approve").textContent = p.risk === "pedir" ? "Continuar" : "Permitir";
    show("approvalNote", p.risk === "pedir");
  }
  const running = task.status === "running";
  show("pause", running);
  show("resume", task.status === "paused" || task.status === "error");
  show("stop", running || task.status === "paused");
  show("clear", !running);
  const n = (task.results || []).length;
  show("results", n > 0);
  $("resCount").textContent = `${n} registro(s) encontrados`;
}

async function loadHistory() {
  const list = await api("/mi-edge/tasks", null, "GET").catch(() => []);
  $("history").innerHTML = "";
  list.slice(0, 20).forEach((t) => {
    const li = document.createElement("li");
    li.textContent = `${new Date(t.created_at).toLocaleString("pt-BR")} · ${STATUS[t.status] || t.status} · ${t.task.slice(0, 70)} (${(t.results || []).length} itens)`;
    $("history").appendChild(li);
  });
}

async function pollQueued() {
  if (current && current.status === "running") return;
  const { task } = await api("/mi-edge/tasks/next", null, "GET").catch(() => ({}));
  queued = task || null;
  show("queued", !!queued);
  if (queued) {
    $("queuedText").textContent = queued.task;
    $("queuedDomains").textContent = queued.domains?.length ? `Sites: ${queued.domains.join(", ")}` : "";
  }
}

async function refreshVault() {
  const entries = await vaultOpenEntries();
  show("vaultLocked", !entries);
  show("vaultOpen", !!entries);
  $("vaultList").innerHTML = "";
  (entries || []).forEach((e, i) => {
    const li = document.createElement("li");
    li.textContent = `${e.domain} — ${e.username} `;
    const b = document.createElement("button");
    b.className = "link"; b.textContent = "remover";
    b.onclick = async () => { const pin = prompt("PIN do cofre"); if (!pin) return; entries.splice(i, 1); await vaultSave(pin, entries); refreshVault(); };
    li.appendChild(b);
    $("vaultList").appendChild(li);
  });
}

async function boot() {
  const { token } = await chrome.storage.local.get({ token: "" });
  show("login", !token);
  show("app", !!token);
  show("logout", !!token);
  if (!token) return;
  const { task } = await send({ type: "get" });
  render(task);
  refreshVault();
  loadHistory();
  pollQueued();
}

$("doLogin").onclick = async () => {
  $("loginErr").textContent = "";
  try {
    const r = await fetch(`${MI_SERVER}/api/auth/login`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email: $("email").value.trim(), password: $("password").value }) });
    const d = await r.json();
    if (!r.ok || !d.token) throw new Error(d.detail || "Login inválido");
    await chrome.storage.local.set({ token: d.token });
    $("password").value = "";
    boot();
  } catch (e) { $("loginErr").textContent = e.message; }
};
$("logout").onclick = async () => { await chrome.storage.local.remove("token"); boot(); };

$("start").onclick = async () => {
  const text = $("taskText").value.trim();
  if (!text) return;
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  const domains = [hostOf(tab.url), ...$("taskDomains").value.split(/[\s,;]+/).map((d) => d.replace(/^https?:\/\//, "").split("/")[0].replace(/^www\./, ""))].filter(Boolean);
  if (!(await grant(domains))) { alert("Sem autorização para o site, a MI Edge não consegue ler a página."); return; }
  const r = await send({ type: "start", text, allowInteract: $("allowInteract").checked, domains });
  if (r?.error) alert(r.error); else $("taskText").value = "";
};
$("qStart").onclick = async () => {
  if (!queued) return;
  if (!(await grant(queued.domains || []))) { alert("Autorize os sites da tarefa para a MI Edge continuar."); return; }
  send({ type: "startQueued", queued: { ...queued, allowInteract: $("qInteract").checked } });
  show("queued", false);
};
$("qRefuse").onclick = async () => { if (queued) await api(`/mi-edge/tasks/${queued.id}/stop`).catch(() => {}); show("queued", false); };

$("approve").onclick = async () => {
  const p = current?.pending;
  let domain;
  if (p?.risk === "fora_do_dominio") {
    domain = hostOf(p.args.url);
    if (!(await grant([domain]))) { send({ type: "answer", ok: false }); return; }
  }
  send({ type: "answer", ok: true, domain, note: $("approvalNote").value });
  $("approvalNote").value = "";
};
$("deny").onclick = () => send({ type: "answer", ok: false });
$("pause").onclick = () => send({ type: "pause" });
$("resume").onclick = () => send({ type: "resume" });
$("stop").onclick = () => send({ type: "stop" });
$("clear").onclick = () => { send({ type: "clear" }); render(null); loadHistory(); };
$("csv").onclick = () => {
  const rows = current?.results || [];
  const cols = [...new Set(rows.flatMap((r) => Object.keys(r)))];
  const esc = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
  const csv = [cols.map(esc).join(";"), ...rows.map((r) => cols.map((c) => esc(r[c])).join(";"))].join("\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob(["\ufeff" + csv], { type: "text/csv" }));
  a.download = "mi-edge-resultados.csv";
  a.click();
};

$("unlock").onclick = async () => {
  const pin = $("pin").value;
  if (pin.length < 6) { $("vaultMsg").textContent = "Use um PIN com pelo menos 6 caracteres."; return; }
  try { await vaultUnlock(pin); $("pin").value = ""; $("vaultMsg").textContent = "Cofre desbloqueado até fechar o Chrome."; refreshVault(); }
  catch (_) { $("vaultMsg").textContent = "PIN incorreto."; }
};
$("vAdd").onclick = async () => {
  const entries = (await vaultOpenEntries()) || [];
  const domain = $("vDomain").value.trim().replace(/^https?:\/\//, "").split("/")[0].replace(/^www\./, "").toLowerCase();
  if (!domain || !$("vUser").value || !$("vPass").value) { $("vaultMsg").textContent = "Preencha domínio, usuário e senha."; return; }
  const pin = prompt("Confirme o PIN do cofre");
  if (!pin) return;
  try { await vaultUnlock(pin); } catch (_) { if (entries.length) { $("vaultMsg").textContent = "PIN incorreto."; return; } }
  entries.push({ domain, username: $("vUser").value, password: $("vPass").value });
  await vaultSave(pin, entries);
  $("vUser").value = ""; $("vPass").value = ""; $("vDomain").value = "";
  $("vaultMsg").textContent = "Login salvo no cofre.";
  refreshVault();
};

chrome.runtime.onMessage.addListener((m) => { if (m.type === "state") render(m.task); });
setInterval(pollQueued, 5000);
boot();
