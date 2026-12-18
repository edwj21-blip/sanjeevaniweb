/* SANJEEVANI front-end: language draft preservation, 5-outcome call flow,
   real-time popups (AJAX polling), registration history toggle, DOB check, web push. */
(function () {
  'use strict';
  const SJ = window.SJ || { i18n: {}, urls: {} };
  const T = SJ.i18n;

  function csrf() {
    const m = document.querySelector('meta[name="csrf-token"]');
    return m ? m.content : '';
  }

  async function post(url, data, json) {
    const opts = { method: 'POST', credentials: 'same-origin', headers: { 'X-CSRFToken': csrf() } };
    if (json) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(data || {});
    } else {
      opts.body = new URLSearchParams(data || {});
    }
    const r = await fetch(url, opts);
    let body = {};
    try { body = await r.json(); } catch (e) { /* non-JSON */ }
    return { ok: r.ok, status: r.status, body };
  }

  function el(tag, attrs, children) {
    const n = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (k === 'class') n.className = v;
      else if (k === 'text') n.textContent = v;
      else n.setAttribute(k, v);
    });
    (children || []).forEach(c => n.appendChild(c));
    return n;
  }

  function modal(id) {
    const node = document.getElementById(id);
    return node ? bootstrap.Modal.getOrCreateInstance(node) : null;
  }
  window.SJ_post = post;

  /* ───────── 0. Language preference & form draft preservation across switch ───────── */
  try {
    if (SJ.lang) localStorage.setItem('sj_lang', SJ.lang);
  } catch (e) { /* storage disabled */ }

  const draftKey = 'sj_draft:' + window.location.pathname;
  try {
    const saved = sessionStorage.getItem(draftKey);
    if (saved) {
      sessionStorage.removeItem(draftKey);
      const values = JSON.parse(saved);
      Object.entries(values).forEach(([name, val]) => {
        const els = document.querySelectorAll('main [name="' + CSS.escape(name) + '"]');
        els.forEach(input => {
          if (input.type === 'checkbox') input.checked = !!val;
          else if (input.type === 'radio') input.checked = (input.value === val);
          else if (input.type !== 'password' && input.type !== 'hidden') input.value = val;
        });
      });
    }
  } catch (e) { /* ignore draft errors */ }

  document.querySelectorAll('.js-lang-form').forEach(form => {
    form.addEventListener('submit', function (e) {
      const submitter = e.submitter;
      const chosenLang = submitter ? submitter.value : '';
      try {
        if (chosenLang) localStorage.setItem('sj_lang', chosenLang);
        const snapshot = {};
        document.querySelectorAll('main input, main select, main textarea').forEach(input => {
          if (!input.name || input.name === 'csrfmiddlewaretoken' || input.type === 'password' || input.type === 'hidden') return;
          if (input.type === 'checkbox') snapshot[input.name] = input.checked;
          else if (input.type === 'radio') { if (input.checked) snapshot[input.name] = input.value; }
          else snapshot[input.name] = input.value;
        });
        if (Object.keys(snapshot).length) {
          sessionStorage.setItem(draftKey, JSON.stringify(snapshot));
        }
      } catch (err) { /* ignore */ }
    });
  });

  /* ───────── 1. Receiver: Call Now → dialer → 5 Call Outcomes ───────── */
  let callReady = false;
  let callShown = false;
  let pendingCall = null;

  function showCallConfirm(info) {
    if (callShown || !info) return;
    const m = modal('callConfirmModal');
    if (!m) return;
    callShown = true;
    pendingCall = info;
    const nameEl = document.getElementById('callConfirmName');
    if (nameEl) nameEl.textContent = info.name || '';
    m.show();
  }

  document.addEventListener('click', async function (e) {
    const btn = e.target.closest('.js-call-btn');
    if (!btn) return;
    e.preventDefault();
    btn.disabled = true;
    try {
      const res = await post(btn.dataset.url, {});
      if (!res.ok || !res.body.ok) { alert(res.body.error || T.errorGeneric); return; }
      if (res.body.duplicate) { alert(T.requestExists); return; }
      sessionStorage.setItem('sj_dialed', '1');
      callReady = false;
      let wasHidden = false;
      const onVis = () => {
        if (document.visibilityState === 'hidden') wasHidden = true;
        else if (wasHidden) { callReady = true; poll(); document.removeEventListener('visibilitychange', onVis); }
      };
      document.addEventListener('visibilitychange', onVis);
      setTimeout(() => { callReady = true; poll(); }, 6000);
      window.location.href = res.body.tel;
    } catch (err) { alert(T.errorGeneric); }
    finally { setTimeout(() => { btn.disabled = false; }, 1500); }
  });

  const outcomeButtons = document.querySelectorAll('.js-call-outcome');
  async function submitCallOutcome(outcome) {
    if (!pendingCall) return;
    outcomeButtons.forEach(b => { b.disabled = true; });
    try {
      const res = await post('/api/call-outcome/' + pendingCall.id + '/', { outcome });
      if (res.ok && res.body && res.body.ok) {
        if (res.body.confirmation_created && T.outcomeAgreedSaved) {
          /* confirmation created for donor */
        }
      }
    } finally {
      outcomeButtons.forEach(b => { b.disabled = false; });
      const m = modal('callConfirmModal');
      if (m) m.hide();
      callShown = false;
      pendingCall = null;
      sessionStorage.removeItem('sj_dialed');
      if (window.location.pathname.includes('/dashboard/receiver/')) {
        window.location.reload();
      }
    }
  }
  outcomeButtons.forEach(btn => {
    btn.addEventListener('click', () => submitCallOutcome(btn.dataset.outcome));
  });

  // Also allow inline outcome submission on Receiver Call History page
  document.addEventListener('click', async function (e) {
    const btn = e.target.closest('.js-inline-outcome');
    if (!btn) return;
    btn.disabled = true;
    try {
      const res = await post(btn.dataset.url, { outcome: btn.dataset.outcome });
      if (res.ok && res.body && res.body.ok) window.location.reload();
      else alert((res.body && res.body.error) || T.errorGeneric);
    } finally {
      btn.disabled = false;
    }
  });

  /* ───────── 2. Donor confirmation popup + inline dashboard buttons ───────── */
  let donorShownId = null;
  function showDonorRequest(r) {
    if (donorShownId === r.id) return;
    const m = modal('donorRequestModal');
    if (!m) return;
    donorShownId = r.id;
    document.getElementById('donorUnavailNote').classList.toggle('d-none', r.can_accept);
    document.getElementById('donorAccept').disabled = !r.can_accept;
    const meta = document.getElementById('donorRequestMeta');
    if (meta) {
      meta.textContent = r.receiver_name ? (r.receiver_name + (r.created_at ? ' · ' + r.created_at : '')) : '';
    }
    m.show();
  }

  async function donorAnswer(action) {
    const id = donorShownId;
    if (!id) return;
    const a = document.getElementById('donorAccept'), d = document.getElementById('donorDecline');
    a.disabled = d.disabled = true;
    const res = await post('/api/respond/' + id + '/', { action });
    if (!res.ok && res.body.error) alert(res.body.error);
    const m = modal('donorRequestModal');
    if (m) m.hide();
    donorShownId = null;
    a.disabled = d.disabled = false;
    if (window.location.pathname.includes('/dashboard/donor/')) {
      window.location.reload();
    } else {
      poll();
    }
  }
  const dAcc = document.getElementById('donorAccept'), dDec = document.getElementById('donorDecline');
  if (dAcc) {
    dAcc.addEventListener('click', () => donorAnswer('accept'));
    dDec.addEventListener('click', () => donorAnswer('decline'));
  }

  document.addEventListener('click', async function (e) {
    const btn = e.target.closest('.js-inline-respond');
    if (!btn) return;
    btn.disabled = true;
    try {
      const res = await post(btn.dataset.url, { action: btn.dataset.action });
      if (!res.ok && res.body && res.body.error) alert(res.body.error);
      window.location.reload();
    } finally {
      btn.disabled = false;
    }
  });

  /* ───────── 3. Receiver result popup ───────── */
  let resultShownId = null;
  function row(k, v) {
    return el('div', { class: 'info-row' }, [el('span', { class: 'k', text: k }), el('strong', { text: v })]);
  }
  function showReceiverResult(u) {
    if (resultShownId === u.id) return;
    const m = modal('receiverResultModal');
    if (!m) return;
    resultShownId = u.id;
    const body = document.getElementById('receiverResultBody');
    body.replaceChildren();
    const ack = () => post('/api/ack/' + u.id + '/', {}).catch(() => {});
    if (u.status === 'donor_confirmed') {
      body.appendChild(el('i', { class: 'bi bi-check-circle-fill fs-1 text-success' }));
      body.appendChild(el('h4', { class: 'mt-2 text-success', text: T.donorConfirmed }));
      body.appendChild(el('p', { text: T.donorConfirmedMsg }));
      const box = el('div', { class: 'text-start mb-3' }, [
        row(u.name, u.blood_group),
        row(T.locality, u.locality + ', ' + u.district),
        row(T.mobile, u.mobile),
        row(T.status, T.confirmedStatus),
      ]);
      body.appendChild(box);
      const go = el('a', { class: 'btn btn-sj btn-lg w-100 mb-2', href: u.hospital_url, text: T.selectHospital });
      go.addEventListener('click', e => {
        e.preventDefault();
        ack().finally(() => { window.location.href = u.hospital_url; });
      });
      body.appendChild(go);
      const later = el('button', { class: 'btn btn-link text-muted', type: 'button', text: T.ok });
      later.addEventListener('click', () => { ack(); m.hide(); resultShownId = null; });
      body.appendChild(later);
    } else {
      body.appendChild(el('i', { class: 'bi bi-x-circle-fill fs-1 text-danger' }));
      body.appendChild(el('h5', { class: 'mt-2', text: T.donorDeclinedMsg }));
      const ok = el('button', { class: 'btn btn-sj btn-lg w-100 mt-3', type: 'button', text: T.ok });
      ok.addEventListener('click', () => { ack(); m.hide(); resultShownId = null; });
      body.appendChild(ok);
    }
    m.show();
  }

  /* ───────── polling ───────── */
  let polling = false;
  let firstPoll = true;
  async function poll() {
    if (!SJ.authenticated || polling || document.visibilityState === 'hidden') return;
    polling = true;
    try {
      const r = await fetch(SJ.urls.poll, { credentials: 'same-origin' });
      if (!r.ok) return;
      const d = await r.json();
      const badge = document.getElementById('notifBadge');
      if (badge) { badge.textContent = d.unread; badge.classList.toggle('d-none', !d.unread); }
      if (d.donor_requests.length) showDonorRequest(d.donor_requests[0]);
      else if (d.receiver_updates.length) showReceiverResult(d.receiver_updates[0]);
      else if (d.call_pending && (callReady || firstPoll)) showCallConfirm(d.call_pending);
    } catch (e) { /* offline – try again next tick */ }
    finally { polling = false; firstPoll = false; }
  }
  if (SJ.authenticated) {
    poll();
    setInterval(poll, 5000);
    document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') poll(); });
  }

  /* ───────── 4. Registration: First-time vs Previously donated + 3-month preview ───────── */
  const histRadios = document.querySelectorAll('input[name="donation_history_choice"]');
  const lastWrap = document.getElementById('lastDonationWrap');
  const lastDateInput = document.getElementById('id_last_donation_date');
  const nextEstEl = document.getElementById('nextEligibleEstimate');

  function add3Months(isoStr) {
    const p = isoStr.split('-');
    if (p.length !== 3) return null;
    const y = +p[0], m = +p[1] - 1, d = +p[2];
    const targetMonthIndex = m + 3;
    const ty = y + Math.floor(targetMonthIndex / 12);
    const tm = targetMonthIndex % 12;
    const maxDay = new Date(ty, tm + 1, 0).getDate();
    return new Date(ty, tm, Math.min(d, maxDay));
  }

  function updateHistoryVisibility() {
    if (!histRadios.length || !lastWrap) return;
    let selected = 'first_time';
    histRadios.forEach(r => { if (r.checked) selected = r.value; });
    const prev = selected === 'previously_donated';
    lastWrap.classList.toggle('d-none', !prev);
    if (lastDateInput) {
      if (!prev && nextEstEl) nextEstEl.textContent = '';
      else updateEligibleEstimate();
    }
  }

  function updateEligibleEstimate() {
    if (!lastDateInput || !nextEstEl) return;
    if (!lastDateInput.value) { nextEstEl.textContent = ''; return; }
    const dt = add3Months(lastDateInput.value);
    if (!dt || isNaN(dt.getTime())) { nextEstEl.textContent = ''; return; }
    nextEstEl.textContent = (T.estEligiblePrefix || 'Estimated next eligible date (3 months): ') + dt.toLocaleDateString();
  }

  if (histRadios.length) {
    histRadios.forEach(r => r.addEventListener('change', updateHistoryVisibility));
    if (lastDateInput) lastDateInput.addEventListener('change', updateEligibleEstimate);
    updateHistoryVisibility();
  }

  /* ───────── 5. DOB: live exact-age check (server re-validates) ───────── */
  const dob = document.getElementById('id_date_of_birth');
  if (dob) {
    const live = document.getElementById('dobLive');
    const calc = (s) => {
      const p = s.split('-'); if (p.length !== 3) return null;
      const b = new Date(+p[0], +p[1] - 1, +p[2]), n = new Date();
      let age = n.getFullYear() - b.getFullYear();
      if (n.getMonth() < b.getMonth() || (n.getMonth() === b.getMonth() && n.getDate() < b.getDate())) age--;
      return age;
    };
    const check = () => {
      if (!dob.value) { if (live) live.textContent = ''; dob.setCustomValidity(''); return true; }
      const age = calc(dob.value);
      const bad = age === null || age < 18;
      if (live) {
        live.className = 'dob-live ' + (bad ? 'bad' : 'ok');
        live.textContent = bad ? T.under18 : (T.age || 'Age') + ': ' + age;
      }
      dob.setCustomValidity(bad ? T.under18 : '');
      return !bad;
    };
    dob.addEventListener('input', check);
    dob.addEventListener('change', check);
    check();
    if (dob.form) {
      dob.form.addEventListener('submit', e => {
        if (!check()) { e.preventDefault(); dob.reportValidity(); }
      });
    }
  }

  /* ───────── 6. Web Push (optional, never forced) ───────── */
  function b64ToUint8(b64) {
    const pad = '='.repeat((4 - b64.length % 4) % 4);
    const raw = atob((b64 + pad).replace(/-/g, '+').replace(/_/g, '/'));
    return Uint8Array.from([...raw].map(c => c.charCodeAt(0)));
  }
  const pushOn = document.getElementById('pushEnable'), pushOff = document.getElementById('pushDisable');
  const pushMsg = document.getElementById('pushMsg');
  function say(t) { if (pushMsg) pushMsg.textContent = t; }
  if (pushOn) {
    pushOn.addEventListener('click', async () => {
      if (!('serviceWorker' in navigator) || !('PushManager' in window)) return say(T.pushUnsupported);
      try {
        const perm = await Notification.requestPermission();
        if (perm !== 'granted') return say(T.pushDenied);
        const reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
        await navigator.serviceWorker.ready;
        let sub = await reg.pushManager.getSubscription();
        if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToUint8(pushOn.dataset.key) });
        const res = await post('/push/subscribe/', sub.toJSON(), true);
        say(res.ok ? T.pushOn : T.errorGeneric);
      } catch (err) { say(T.errorGeneric); }
    });
    pushOff.addEventListener('click', async () => {
      try {
        const reg = await navigator.serviceWorker.getRegistration('/');
        const sub = reg && await reg.pushManager.getSubscription();
        if (sub) { await post('/push/unsubscribe/', { endpoint: sub.endpoint }, true); await sub.unsubscribe(); }
        say(T.pushOff);
      } catch (err) { say(T.errorGeneric); }
    });
  }
})();
