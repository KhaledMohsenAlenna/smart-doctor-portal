// S1: login and register (recover / reset password arrive in Phase 5).
const alertBox = document.getElementById("alert");
const forms = { login: document.getElementById("login-form"),
                register: document.getElementById("register-form") };
const tabs = { login: document.getElementById("tab-login"),
               register: document.getElementById("tab-register") };

function selectTab(name) {
  Object.keys(forms).forEach(k => {
    forms[k].classList.toggle("hidden", k !== name);
    tabs[k].setAttribute("aria-selected", String(k === name));
  });
  clearAlert(alertBox);
}
tabs.login.onclick = () => selectTab("login");
tabs.register.onclick = () => selectTab("register");

forms.login.addEventListener("submit", async (e) => {
  e.preventDefault();
  clearAlert(alertBox);
  const btn = document.getElementById("login-btn");
  btn.disabled = true;
  try {
    await api("/auth/login", { method: "POST", body: {
      email: document.getElementById("login-email").value,
      password: document.getElementById("login-password").value } });
    window.location.href = "/search.html";   // patient dashboard (S4) replaces this later
  } catch (err) {
    // 401 = generic wrong credentials, 429 = temporarily locked, 403 = inactive account
    showAlert(alertBox, "error", err.message);
  } finally { btn.disabled = false; }
});

forms.register.addEventListener("submit", async (e) => {
  e.preventDefault();
  clearAlert(alertBox);
  forms.register.querySelectorAll(".field-error").forEach(n => n.textContent = "");
  const btn = document.getElementById("reg-btn");
  btn.disabled = true;
  try {
    await api("/auth/register", { method: "POST", body: {
      full_name: document.getElementById("reg-name").value,
      email: document.getElementById("reg-email").value,
      password: document.getElementById("reg-password").value,
      phone: document.getElementById("reg-phone").value,
      date_of_birth: document.getElementById("reg-dob").value } });
    forms.register.reset();
    selectTab("login");
    showAlert(alertBox, "ok", "Account created. Check your e-mail to verify it, then log in.");
  } catch (err) {
    showAlert(alertBox, "error", err.message);
    Object.entries(err.details || {}).forEach(([field, msg]) => {
      const n = forms.register.querySelector('[data-for="' + field + '"]');
      if (n) n.textContent = msg;
    });
  } finally { btn.disabled = false; }
});
