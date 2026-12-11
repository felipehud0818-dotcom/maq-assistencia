/* global MI_SERVER, chrome, importScripts, vaultFor, hostOf */
importScripts("config.js", "vault.js");
chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});

// Estado persistido (sobrevive ao fechamento do painel/navegador): chrome.storage.local "task".
let task = null;
let approvalResolver = null;
let keepAlive = null;
let lastEls = {};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function publish() {
  await chrome.storage.local.set({ task });
  chrome.runtime.sendMessage({ type: "state", task }).catch(() => {});
}
function log(text, kind = "mi") {
  task.log.push({ text, kind, at: Date.now() });
  task.log = task.log.slice(-300);
  publish();
}
function notify(id, title, message, extra = {}) {
  chrome.notifications.create(id, { type: "basic", iconUrl: "icon.png", title, message: String(message).slice(0, 250), priority: 2, ...extra });
}

// ---------- Leitura da página (roda dentro da aba) ----------
function snapshotInPage() {
  const sel = 'a[href],button,input:not([type=hidden]),textarea,select,[role=button],[role=link],[role=tab],[role=menuitem],[role=option],[onclick],[contenteditable=true]';
  document.querySelectorAll("[data-mi-idx]").forEach((e) => e.removeAttribute("data-mi-idx"));
  const els = [];
  let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    if (r.width < 2 || r.height < 2 || st.visibility === "hidden" || st.display === "none") continue;
    if (r.bottom < -300 || r.top > innerHeight * 3) continue;
    el.setAttribute("data-mi-idx", String(i));
    const type = (el.getAttribute("type") || "").toLowerCase();
    const isPwd = type === "password";
    const form = el.closest("form");
    const loginForm = !!(form && form.querySelector("input[type=password]"));
    // Senhas e campos de formulários de login: nunca o valor. Demais campos: valor curto para conferir a digitação.
    const val = !isPwd && !loginForm && (el.tagName === "INPUT" || el.tagName === "TEXTAREA") ? String(el.value || "").slice(0, 60) : "";
    const label = (el.getAttribute("aria-label") || el.getAttribute("placeholder") || el.innerText || el.getAttribute("title") ||
      el.getAttribute("name") || (el.tagName === "INPUT" ? "" : el.getAttribute("value")) || "").trim().replace(/\s+/g, " ");
    els.push({
      i, tag: el.tagName.toLowerCase(), type, label: (label + (val ? ` = "${val}"` : "") + (isPwd ? " (senha)" : "")).slice(0, 110),
      href: el.getAttribute("href") || "",
      options: el.tagName === "SELECT" ? [...el.options].slice(0, 30).map((o) => o.text.trim()) : undefined,
      in_form_sensitive: !!(form && /senha|password|pagamento|cart[aã]o/i.test(form.innerText || "")),
      desc: { id: el.id || "", name: el.getAttribute("name") || "", aria: el.getAttribute("aria-label") || "", text: (el.innerText || "").trim().slice(0, 60), tag: el.tagName },
    });
    if (++i >= 150) break;
  }
  const tables = [...document.querySelectorAll("table")].filter((t) => t.rows.length > 1).slice(0, 4).map((t) => {
    const rows = [...t.rows].slice(0, 80).map((r) => [...r.cells].map((c) => c.innerText.trim().replace(/\s+/g, " ").slice(0, 80)));
    return { headers: rows[0], rows: rows.slice(1), total_rows: t.rows.length - 1 };
  });
  const text = (document.body?.innerText || "").slice(0, 6000);
  return { url: location.href, title: document.title, text, elements: els, tables };
}

function actInPage(name, args, desc) {
  let el = args.indice !== undefined ? document.querySelector(`[data-mi-idx="${args.indice}"]`) : null;
  if (!el && desc) {
    // Seletor resiliente: a página mudou, procura o mesmo elemento pelos atributos.
    el = (desc.id && document.getElementById(desc.id)) ||
      (desc.name && document.querySelector(`${desc.tag}[name="${CSS.escape(desc.name)}"]`)) ||
      (desc.aria && document.querySelector(`[aria-label="${CSS.escape(desc.aria)}"]`)) ||
      [...document.querySelectorAll(desc.tag)].find((e) => desc.text && (e.innerText || "").trim().startsWith(desc.text)) || null;
  }
  if (["clicar", "digitar", "selecionar"].includes(name) && !el) return { error: `Elemento [${args.indice}] não encontrado` };
  if (el) {
    el.scrollIntoView({ block: "center" });
    el.style.outline = "3px solid #2563eb";
    setTimeout(() => { el.style.outline = ""; }, 1200);
  }
  const setVal = (node, v) => {
    const proto = node.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : node.tagName === "SELECT" ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(node, v);
    node.dispatchEvent(new Event("input", { bubbles: true }));
    node.dispatchEvent(new Event("change", { bubbles: true }));
  };
  if (name === "clicar") el.click();
  if (name === "digitar") {
    if ((el.getAttribute("type") || "").toLowerCase() === "password") return { error: "Senha só pode ser preenchida pelo cofre (preencher_credencial)." };
    el.focus();
    if (el.isContentEditable) el.textContent = args.texto; else setVal(el, args.texto);
    if (args.enviar) {
      el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
      if (el.form) { if (el.form.requestSubmit) el.form.requestSubmit(); else el.form.submit(); }
    }
  }
  if (name === "selecionar") {
    const o = [...el.options].find((x) => x.text.trim().toLowerCase() === String(args.opcao).toLowerCase() || x.value === args.opcao) ||
      [...el.options].find((x) => x.text.toLowerCase().includes(String(args.opcao).toLowerCase()));
    if (!o) return { error: `Opção "${args.opcao}" não existe` };
    setVal(el, o.value);
  }
  if (name === "rolar") {
    const d = args.direcao;
    if (d === "topo") window.scrollTo({ top: 0 }); else if (d === "fim") window.scrollTo({ top: document.body.scrollHeight });
    else window.scrollBy({ top: (d === "cima" ? -1 : 1) * innerHeight * 0.85 });
  }
  return { ok: true };
}

function fillCredInPage(iu, ip, user, pass) {
  const u = document.querySelector(`[data-mi-idx="${iu}"]`);
  const p = document.querySelector(`[data-mi-idx="${ip}"]`);
  if (!u || !p || (p.getAttribute("type") || "").toLowerCase() !== "password") return { error: "Campos de login não encontrados" };
  const set = (n, v) => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(n, v);
    n.dispatchEvent(new Event("input", { bubbles: true }));
    n.dispatchEvent(new Event("change", { bubbles: true }));
  };
  set(u, user);
  set(p, pass);
  return { ok: true };
}

function hasTextInPage(t) { return (document.body?.innerText || "").toLowerCase().includes(String(t).toLowerCase()); }

async function waitLoad(tabId) {
  for (let i = 0; i < 80; i++) {
    const t = await chrome.tabs.get(tabId);
    if (t.status === "complete") return;
    await sleep(250);
  }
}

async function snapshot(tabId) {
  try {
    const [res] = await chrome.scripting.executeScript({ target: { tabId }, func: snapshotInPage });
    lastEls = Object.fromEntries((res.result.elements || []).map((e) => [e.i, e.desc]));
    const page = res.result;
    page.elements = page.elements.map(({ desc, ...e }) => e);
    return page;
  } catch (e) {
    const t = await chrome.tabs.get(tabId).catch(() => ({}));
    return { url: t.url, title: t.title, text: "(Sem acesso a esta página: autorize o site na MI Edge ou é uma página interna do Chrome.)", elements: [], tables: [] };
  }
}

async function execute(tabId, { name, args }) {
  try {
    if (name === "navegar") {
      await chrome.tabs.update(tabId, { url: /^https?:\/\//.test(args.url) ? args.url : `https://${args.url}` });
      await sleep(700);
      await waitLoad(tabId);
    } else if (name === "voltar") {
      await chrome.tabs.goBack(tabId);
      await sleep(700);
      await waitLoad(tabId);
    } else if (name === "aguardar") {
      await sleep(Math.min(30, Math.max(1, args.segundos || 3)) * 1000);
    } else if (name === "aguardar_texto") {
      let found = false;
      for (let i = 0; i < 30 && !found; i++) {
        const [r] = await chrome.scripting.executeScript({ target: { tabId }, func: hasTextInPage, args: [args.texto] });
        found = !!r.result;
        if (!found) await sleep(1000);
      }
      return { page: await snapshot(tabId), data: { encontrado: found } };
    } else if (name === "extrair_tabelas") {
      const page = await snapshot(tabId);
      return { page, data: { tabelas: page.tables } };
    } else if (name === "preencher_credencial") {
      const t = await chrome.tabs.get(tabId);
      const v = await vaultFor(t.url);
      if (v.locked) return { error: "Cofre bloqueado: o usuário precisa desbloquear o cofre com o PIN na MI Edge.", page: await snapshot(tabId) };
      if (v.missing) return { error: `Não há login salvo para ${hostOf(t.url)} no cofre da MI Edge.`, page: await snapshot(tabId) };
      const [r] = await chrome.scripting.executeScript({ target: { tabId }, func: fillCredInPage, args: [args.indice_usuario, args.indice_senha, v.entry.username, v.entry.password] });
      if (r.result?.error) return { error: r.result.error, page: await snapshot(tabId) };
      return { page: await snapshot(tabId), data: { credencial_preenchida: true } };
    } else if (name !== "ler_pagina" && name !== "pedir_usuario") {
      const [res] = await chrome.scripting.executeScript({ target: { tabId }, func: actInPage, args: [name, args, lastEls[args.indice] || null] });
      if (res.result?.error) return { error: res.result.error, page: await snapshot(tabId) };
      await sleep(1200);
      await waitLoad(tabId);
    }
    return { page: await snapshot(tabId) };
  } catch (e) {
    return { error: String(e.message || e), page: await snapshot(tabId) };
  }
}

// ---------- Autorizações ----------
function askUser(action) {
  task.pending = action;
  publish();
  const titles = { sensivel: "MI Edge: confirmar ação sensível", credencial: "MI Edge: usar login salvo?", fora_do_dominio: "MI Edge: abrir outro site?", pedir: "MI Edge precisa de você" };
  notify(`mi-ask-${Date.now()}`, titles[action.risk] || "MI Edge precisa da sua permissão", action.description, { requireInteraction: true });
  return new Promise((resolve) => { approvalResolver = resolve; });
}
function answer(res) {
  if (!approvalResolver) return;
  task.pending = null;
  const r = approvalResolver;
  approvalResolver = null;
  chrome.notifications.getAll((ns) => Object.keys(ns).filter((k) => k.startsWith("mi-ask")).forEach((k) => chrome.notifications.clear(k)));
  publish();
  r(res);
}

async function api(path, body, method = "POST") {
  const { token } = await chrome.storage.local.get({ token: "" });
  const r = await fetch(`${MI_SERVER}/api${path}`, {
    method, headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: method === "GET" ? undefined : JSON.stringify(body || {}),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : (d.detail?.message || `Erro ${r.status}`));
  return d;
}

// ---------- Execução da tarefa ----------
async function loop(res) {
  while (!task.stopped && !task.paused) {
    if (res.message) { log(res.message); task.summary = res.message; }
    if (res.done || !res.action) break;
    const a = res.action;
    let result;
    if (a.name === "pedir_usuario") {
      log(`Aguardando você: ${a.args.mensagem}`, "ask");
      const r = await askUser({ ...a, risk: "pedir" });
      if (task.stopped || task.paused) break;
      result = r.ok ? { page: await snapshot(task.tabId), data: { usuario_respondeu: r.note || "continuar" } } : { denied: true, page: await snapshot(task.tabId) };
    } else {
      const auto = a.risk === "leitura" || (a.risk === "interacao" && task.allowInteract);
      const r = auto ? { ok: true } : await askUser(a);
      if (task.stopped || task.paused) break;
      result = r.ok ? await execute(task.tabId, a) : { denied: true, page: await snapshot(task.tabId) };
      if (r.ok && r.domain) result.approved_domain = r.domain;
    }
    task.steps += 1;
    publish();
    res = await api(`/mi-edge/tasks/${task.id}/step`, { tool_call_id: a.id, result });
  }
  if (res.done) {
    task.status = "done";
    notify(`mi-done-${task.id}`, "MI Edge concluiu a tarefa", task.summary || "Tarefa concluída.", { requireInteraction: true });
    const full = await api(`/mi-edge/tasks/${task.id}`, null, "GET").catch(() => null);
    if (full) task.results = full.results || [];
  }
}

async function run(fn) {
  keepAlive = setInterval(() => chrome.runtime.getPlatformInfo(() => {}), 20000);
  try {
    await fn();
  } catch (e) {
    task.status = "error";
    log(`Erro: ${e.message}`, "err");
    notify(`mi-done-${task.id}`, "MI Edge não conseguiu continuar", e.message);
  } finally {
    clearInterval(keepAlive);
    if (task.status === "running" && task.paused) task.status = "paused";
    task.pending = null;
    publish();
  }
}

async function startTask(text, allowInteract, domains) {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  task = { id: null, text, tabId: tab.id, status: "running", log: [], allowInteract, pending: null, stopped: false, paused: false, steps: 0, summary: "", results: [] };
  log(text, "user");
  run(async () => {
    const res = await api("/mi-edge/tasks", { task: text, page: await snapshot(tab.id), domains });
    task.id = res.task_id;
    await loop(res);
  });
}

async function resumeTask(queued) {
  // Tarefa enviada pela Mi (queued) ou retomada após pausa/erro/reinício.
  if (queued) {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    let tabId = tab?.id;
    const d = (queued.domains || [])[0];
    const onSite = d && (hostOf(tab?.url) === d || hostOf(tab?.url).endsWith(`.${d}`));
    if (queued.start_url || (d && !onSite)) {
      const nt = await chrome.tabs.create({ url: queued.start_url || `https://${d}` });
      tabId = nt.id;
      await sleep(800);
      await waitLoad(tabId);
    }
    task = { id: queued.id, text: queued.task, tabId, status: "running", log: [{ text: queued.task, kind: "user", at: Date.now() }], allowInteract: queued.allowInteract, pending: null, stopped: false, paused: false, steps: 0, summary: "", results: [] };
  } else {
    task.status = "running";
    task.paused = false;
    task.stopped = false;
  }
  publish();
  run(async () => {
    const res = await api(`/mi-edge/tasks/${task.id}/resume`, { page: await snapshot(task.tabId) });
    await loop(res);
  });
}

chrome.notifications.onClicked.addListener(() => {
  if (task?.tabId) chrome.tabs.update(task.tabId, { active: true }).catch(() => {});
});

// Tarefas enviadas pela Mi começam sozinhas (a confirmação do cartão na Mi é a autorização da tarefa).
let lastAuto = null;
async function pollQueue() {
  if (task && task.status === "running") return;
  const { token } = await chrome.storage.local.get({ token: "" });
  if (!token) return;
  const { task: q } = await api("/mi-edge/tasks/next", null, "GET").catch(() => ({}));
  if (!q || lastAuto === q.id) return;
  const origins = (q.domains || []).flatMap((d) => [`https://${d}/*`, `https://*.${d}/*`]);
  const allowed = !origins.length || (await chrome.permissions.contains({ origins }).catch(() => false));
  if (!allowed) {
    notify(`mi-perm-${q.id}`, "MI Edge: autorize o site", `Abra o painel da MI Edge e toque em Iniciar para liberar ${q.domains.join(", ")}.`, { requireInteraction: true });
    lastAuto = q.id;
    return;
  }
  lastAuto = q.id;
  notify(`mi-start-${q.id}`, "MI Edge começou uma tarefa da Mi", q.task);
  resumeTask({ ...q, allowInteract: q.allow_interact !== false });
}
chrome.alarms.create("mi-queue", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((a) => { if (a.name === "mi-queue") pollQueue(); });
chrome.runtime.onStartup.addListener(() => pollQueue());

chrome.storage.local.get("task").then(({ task: saved }) => {
  if (saved) {
    task = saved;
    if (task.status === "running") { task.status = "paused"; task.paused = true; publish(); }
  }
});

chrome.runtime.onMessage.addListener((msg, _s, reply) => {
  if (msg.type === "get") reply({ task });
  if (msg.type === "start") {
    if (task?.status === "running") reply({ error: "Já existe uma tarefa em andamento." });
    else { startTask(msg.text, msg.allowInteract, msg.domains || []); reply({ ok: true }); }
  }
  if (msg.type === "startQueued") { resumeTask(msg.queued); reply({ ok: true }); }
  if (msg.type === "answer") { answer({ ok: msg.ok, domain: msg.domain, note: msg.note }); reply({ ok: true }); }
  if (msg.type === "pause" && task) {
    task.paused = true;
    answer({ ok: false });
    if (task.id) api(`/mi-edge/tasks/${task.id}/pause`).catch(() => {});
    task.status = "paused";
    log("Tarefa pausada.");
    reply({ ok: true });
  }
  if (msg.type === "resume" && task?.id) { resumeTask(null); reply({ ok: true }); }
  if (msg.type === "stop" && task) {
    task.stopped = true;
    answer({ ok: false });
    if (task.id) api(`/mi-edge/tasks/${task.id}/stop`).catch(() => {});
    task.status = "stopped";
    log("Tarefa interrompida.", "err");
    reply({ ok: true });
  }
  if (msg.type === "clear") { task = null; chrome.storage.local.remove("task"); reply({ ok: true }); }
  return false;
});
