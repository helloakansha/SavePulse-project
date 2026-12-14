// Shared helpers for the app pages (ES module).
export const $ = (s, el = document) => el.querySelector(s);
export const $$ = (s, el = document) => [...el.querySelectorAll(s)];

export const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const isLocalDev = ['127.0.0.1', 'localhost'].includes(location.hostname) && location.port !== '8000';
export const API_BASE = isLocalDev ? `http://${location.hostname}:8000` : '';
export const API_CREDENTIALS = API_BASE ? 'include' : 'same-origin';

export class ApiError extends Error { constructor(msg, status, data) { super(msg); this.status = status; this.data = data; } }

export async function api(path, body, method) {
  const opts = { method: method || (body ? 'POST' : 'GET'), headers: {}, credentials: API_CREDENTIALS };
  if (body) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  let res;
  try { res = await fetch(API_BASE + '/api/' + path, opts); } catch { throw new ApiError('No connection. Check your internet and try again.', 0); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(data.error || 'Something went wrong. Please try again.', res.status, data);
  return data;
}

let toastT;
export function toast(msg, err) {
  let t = $('.toast');
  if (!t) { t = document.createElement('div'); t.className = 'toast'; t.setAttribute('role', 'status'); document.body.append(t); }
  t.textContent = msg; t.classList.toggle('is-err', !!err); t.classList.add('is-on');
  clearTimeout(toastT); toastT = setTimeout(() => t.classList.remove('is-on'), 3800);
}

export const fmtDate = (iso) => iso ? new Date(String(iso).length === 10 ? iso + 'T00:00:00' : iso).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' }) : '';
export const fmtWhen = (iso) => new Date(iso).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });
export const daysUntil = (iso) => {
  if (!iso) return null;
  const target = new Date(String(iso).length === 10 ? iso + 'T00:00:00' : iso);
  if (Number.isNaN(target.getTime())) return null;
  return Math.ceil((target - new Date(new Date().toDateString())) / 86400000);
};
export const ago = (iso) => {
  const m = Math.round((Date.now() - new Date(iso)) / 60000);
  if (m < 60) return m <= 1 ? 'just now' : m + ' min ago';
  const h = Math.round(m / 60); if (h < 24) return h + ' h ago';
  return Math.round(h / 24) + ' d ago';
};

export const BLOOD_GROUPS = ['A+', 'A-', 'B+', 'B-', 'AB+', 'AB-', 'O+', 'O-'];
export const CITIES = ['Delhi', 'Mumbai', 'Bengaluru', 'Hyderabad', 'Chennai', 'Kolkata', 'Pune', 'Ahmedabad', 'Jaipur', 'Lucknow', 'Chandigarh', 'Noida', 'Gurugram', 'Ghaziabad', 'Faridabad', 'Indore', 'Bhopal', 'Kochi', 'Surat', 'Nagpur', 'Patna', 'Dehradun', 'Coimbatore', 'Visakhapatnam'];

/** Read a form into a plain object. Checkboxes become true/false. */
export function formData(form) {
  const out = {};
  for (const el of form.elements) {
    if (!el.name || el.disabled) continue;
    if (el.type === 'checkbox') out[el.name] = el.checked;
    else if (el.type === 'radio') { if (el.checked) out[el.name] = el.value; }
    else out[el.name] = el.value;
  }
  return out;
}

/** Shows a message inside the form (class form-msg). */
export function formMsg(form, text, ok) {
  let m = $('.form-msg', form);
  if (!m) { m = document.createElement('p'); m.className = 'form-msg'; m.setAttribute('role', 'alert'); const a = $('.form-actions', form); a ? a.before(m) : form.append(m); }
  m.textContent = text; m.className = 'form-msg ' + (ok ? 'is-ok' : 'is-err'); m.hidden = !text;
}

const FIELD_ALIAS = { Name: 'name', City: 'city', 'blood group': 'blood_group', sex: 'sex', 'Date of birth': 'dob', Weight: 'weight_kg', Units: 'units', 'Patient name': 'patient_name', Hospital: 'hospital', 'Your name': 'contact_name', urgency: 'urgency', Organisation: 'org_name', 'Expected donors': 'expected_donors' };

/** Submit handler with busy state + error display. fn gets the form data and returns a promise. */
export function bindForm(form, fn) {
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    $$('.is-bad', form).forEach((f) => f.classList.remove('is-bad'));
    formMsg(form, '');
    const btn = $('button[type=submit]', form); const label = btn?.textContent;
    if (btn) { btn.disabled = true; btn.textContent = 'Please wait…'; }
    try { await fn(formData(form), form); }
    catch (err) {
      formMsg(form, err.message);
      const f = err.data?.field; const name = FIELD_ALIAS[f] || f;
      if (name === 'phone') ($('[name=phone]', form) || $('[name=contact_phone]', form))?.closest('.field')?.classList.add('is-bad');
      else if (name === 'email') ($('[name=email]', form) || $('[name=contact_email]', form))?.closest('.field')?.classList.add('is-bad');
      else if (name) $(`[name="${name}"]`, form)?.closest('.field')?.classList.add('is-bad');
    } finally { if (btn) { btn.disabled = false; btn.textContent = label; } }
  });
}

const LOGO = '<svg viewBox="0 0 120 120" aria-hidden="true"><ellipse cx="60" cy="60" rx="54" ry="20" fill="none" stroke="currentColor" stroke-width="7" transform="rotate(-24 60 60)"/><path d="M60 28C60 28 39 52 39 66a21 21 0 0 0 42 0C81 52 60 28 60 28Z" fill="currentColor"/></svg>';

/** Draws the top nav and footer. Returns the logged-in donor (or null). */
export async function chrome() {
  const normPath = (p) => p.split('#')[0].replace(/\.html$/, '').replace(/\/$/, '') || '/';
  const here = normPath(location.pathname);
  const link = (href, text) => `<a href="${href}"${here === normPath(href) ? ' aria-current="page"' : ''}>${text}</a>`;
  const nav = document.createElement('header');
  nav.className = 'anav';
  nav.innerHTML = `<a class="anav__logo" href="/">${LOGO}<span>SavePulse</span></a>
    <nav class="anav__links" aria-label="Main">${link('/request.html', 'Need blood')}${link('/camp.html', 'Host a camp')}${link('/#safety', 'Eligibility')}</nav>
    <a class="btn anav__cta" id="navCta" href="/join.html">Become a donor</a>`;
  document.body.prepend(nav);
  const foot = document.createElement('footer');
  foot.className = 'afoot';
  foot.innerHTML = `<div class="wrap"><div><a href="/">Home</a><a href="/request.html">Need blood</a><a href="/camp.html">Host a camp</a><a href="/privacy.html">Privacy</a></div><div>© ${new Date().getFullYear()} SavePulse · Give blood. Pass it on.</div></div>`;
  document.body.append(foot);
  let donor = null;
  try { donor = (await api('auth?action=me')).donor; } catch { /* offline: leave the default button */ }
  if (donor) { const c = $('#navCta'); c.href = '/account.html'; c.textContent = 'My account'; }
  return donor;
}

export function cityList(id = 'cities') {
  if (document.getElementById(id)) return;
  const dl = document.createElement('datalist'); dl.id = id;
  dl.innerHTML = CITIES.map((c) => `<option value="${c}">`).join('');
  document.body.append(dl);
}
