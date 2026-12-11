/* Cofre local de credenciais da MI Edge.
 * As senhas ficam CRIPTOGRAFADAS (AES-GCM, chave derivada do PIN com PBKDF2) em chrome.storage.local.
 * Depois de desbloqueado, o conteúdo fica só em chrome.storage.session (memória, apaga ao fechar o Chrome).
 * Nada daqui é enviado ao servidor nem ao modelo de IA. */
/* global chrome */
const VAULT_ITER = 250000;
const enc = new TextEncoder();
const dec = new TextDecoder();
const b64 = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf)));
const unb64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));

async function vaultKey(pin, salt) {
  const base = await crypto.subtle.importKey("raw", enc.encode(pin), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "PBKDF2", salt, iterations: VAULT_ITER, hash: "SHA-256" }, base,
    { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
}

async function vaultSave(pin, entries) {
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const key = await vaultKey(pin, salt);
  const data = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, enc.encode(JSON.stringify(entries)));
  await chrome.storage.local.set({ vault: { salt: b64(salt), iv: b64(iv), data: b64(data) } });
  await chrome.storage.session.set({ vaultOpen: entries });
}

async function vaultUnlock(pin) {
  const { vault } = await chrome.storage.local.get("vault");
  if (!vault) { await chrome.storage.session.set({ vaultOpen: [] }); return []; }
  const key = await vaultKey(pin, unb64(vault.salt));
  const plain = await crypto.subtle.decrypt({ name: "AES-GCM", iv: unb64(vault.iv) }, key, unb64(vault.data));
  const entries = JSON.parse(dec.decode(plain));
  await chrome.storage.session.set({ vaultOpen: entries });
  return entries;
}

async function vaultOpenEntries() {
  const { vaultOpen } = await chrome.storage.session.get("vaultOpen");
  return vaultOpen || null;
}

function hostOf(url) {
  try { return new URL(url).hostname.toLowerCase().replace(/^www\./, ""); } catch (_) { return ""; }
}

async function vaultFor(url) {
  const entries = await vaultOpenEntries();
  if (!entries) return { locked: true };
  const h = hostOf(url);
  const e = entries.find((x) => h === x.domain || h.endsWith(`.${x.domain}`));
  return e ? { entry: e } : { missing: true };
}
