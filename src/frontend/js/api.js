// Thin fetch wrapper: JSON in/out, cookies, CSRF header, unified error shape.
const API = "/api/v1";

function getCookie(name) {
  const m = document.cookie.split("; ").find(r => r.startsWith(name + "="));
  return m ? decodeURIComponent(m.split("=")[1]) : "";
}

async function api(path, { method = "GET", body, query } = {}) {
  let url = API + path;
  if (query) {
    const qs = new URLSearchParams();
    Object.entries(query).forEach(([k, v]) => { if (v !== "" && v != null) qs.set(k, v); });
    const s = qs.toString();
    if (s) url += "?" + s;
  }
  const headers = { "Accept": "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") headers["X-CSRF-Token"] = getCookie("csrf_token");

  let res;
  try {
    res = await fetch(url, { method, headers, credentials: "same-origin",
                             body: body !== undefined ? JSON.stringify(body) : undefined });
  } catch (e) {
    throw { status: 0, code: "NETWORK", message: "Cannot reach the server." };
  }
  let data = null;
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (!res.ok) {
    const err = (data && data.error) || {};
    throw { status: res.status, code: err.code || "ERROR",
            message: err.message || "Something went wrong.", details: err.details || {} };
  }
  return data;
}

function showAlert(el, kind, message) {
  el.className = "alert show " + kind;
  el.textContent = message;
}
function clearAlert(el) { el.className = "alert"; el.textContent = ""; }
