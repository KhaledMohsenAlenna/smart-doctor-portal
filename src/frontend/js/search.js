// S2: doctor search (UC-07). Results are built with textContent only (no XSS).
const resultsEl = document.getElementById("results");
const alertBox = document.getElementById("alert");
const pager = document.getElementById("pager");
let page = 1, totalPages = 1;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function formatSlot(utcIso, tz) {
  if (!utcIso) return "No available slots";
  const d = new Date(utcIso);
  return new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short",
                                              timeZone: tz }).format(d);
}

function renderDoctor(d) {
  const card = el("article", "card doc");
  const left = el("div");
  left.append(el("h2", "", d.full_name));
  const sub = el("div", "meta");
  sub.append(el("span", "badge", d.specialty.name), document.createTextNode(" " + d.clinic.name));
  left.append(sub);
  if (d.bio) left.append(el("p", "meta", d.bio));
  const right = el("div");
  right.append(el("div", "meta", "Next available"));
  right.append(el("strong", "", formatSlot(d.next_slot_utc, d.clinic.timezone)));
  const link = el("a", "btn", "View profile & book");
  link.href = "/doctor-profile.html?id=" + encodeURIComponent(d.doctor_id); // S8 (Mai)
  link.style.display = "inline-block";
  right.append(document.createElement("br"), link);
  card.append(left, right);
  return card;
}

async function runSearch() {
  clearAlert(alertBox);
  resultsEl.replaceChildren(el("div", "loading", "Searching…"));
  try {
    const data = await api("/doctors", { query: {
      q: document.getElementById("f-q").value.trim(),
      specialty_id: document.getElementById("f-specialty").value,
      clinic_id: document.getElementById("f-clinic").value,
      date: document.getElementById("f-date").value,
      page, page_size: 10 } });
    resultsEl.replaceChildren();
    if (!data.items.length) {
      resultsEl.append(el("div", "empty", "No doctors match your search."));  // empty state
    } else {
      data.items.forEach(d => resultsEl.append(renderDoctor(d)));
    }
    totalPages = Math.max(1, Math.ceil(data.total / data.page_size));
    pager.classList.toggle("hidden", totalPages <= 1);
    document.getElementById("page-info").textContent = "Page " + data.page + " of " + totalPages;
    document.getElementById("prev").disabled = data.page <= 1;
    document.getElementById("next").disabled = data.page >= totalPages;
  } catch (err) {
    resultsEl.replaceChildren();
    showAlert(alertBox, "error", err.message);
  }
}

async function loadFilters() {
  try {
    const f = await api("/doctors/filters");
    f.specialties.forEach(s => document.getElementById("f-specialty").append(new Option(s.name, s.id)));
    f.clinics.forEach(c => document.getElementById("f-clinic").append(new Option(c.name, c.id)));
  } catch (err) { showAlert(alertBox, "error", err.message); }
}

async function loadSessionState() {
  try {
    await api("/auth/me");
    document.getElementById("login-link").classList.add("hidden");
    document.getElementById("logout-btn").classList.remove("hidden");
  } catch (e) { /* guest: search is public */ }
}

document.getElementById("search-form").addEventListener("submit", (e) => {
  e.preventDefault(); page = 1; runSearch();
});
document.getElementById("prev").onclick = () => { if (page > 1) { page--; runSearch(); } };
document.getElementById("next").onclick = () => { if (page < totalPages) { page++; runSearch(); } };
document.getElementById("logout-btn").onclick = async () => {
  try { await api("/auth/logout", { method: "POST" }); } catch (e) { /* already out */ }
  window.location.href = "/auth.html";
};

loadFilters(); loadSessionState(); runSearch();
