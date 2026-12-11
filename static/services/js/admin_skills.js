/* Manage Skills (admin).
   1. Lists (Skills, Skill Requests): the search, filters and pages are done by the server
      (static/js/admin_filters.js sends the form).
   2. Pop-ups: [data-open] opens a <dialog class="ql-modal">, [data-close] closes it.
   3. Add / Edit form: the name is needed and must not be used by another skill.
   4. Decision form: a note is needed to reject.
   Forms with data-demo save nothing yet: they show a demo message instead.
   BACKEND: remove data-demo from a form once its view exists. */
(function () {
  /* ---------- 2. Pop-ups ---------- */
  document.querySelectorAll('[data-open]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var d = document.getElementById(btn.dataset.open);
      if (d) d.showModal();
    });
  });
  document.querySelectorAll('.ql-modal').forEach(function (d) {
    d.querySelectorAll('[data-close]').forEach(function (b) {
      b.addEventListener('click', function () { d.close(); });
    });
    d.addEventListener('click', function (e) { if (e.target === d) d.close(); });
  });

  /* Demo message (nothing is saved yet) */
  var msg = document.querySelector('[data-demo-msg]');
  function demo(form) {
    var d = form.closest('dialog');
    if (d) d.close();
    if (msg) {
      msg.firstElementChild.textContent = form.getAttribute('data-demo');
      msg.hidden = false;
    }
  }
  function showError(input, el, text) {
    input.setAttribute('aria-invalid', text ? 'true' : 'false');
    el.textContent = text || '';
    el.hidden = !text;
  }

  /* ---------- 3. Add / Edit form ---------- */
  var skillForm = document.querySelector('[data-skill-form]');
  if (skillForm) {
    var nameInput = skillForm.querySelector('[data-name]');
    var nameErr = skillForm.querySelector('[data-err-name]');
    var listEl = document.getElementById('skill-names');
    var taken = (listEl ? JSON.parse(listEl.textContent) : []).map(function (n) { return n.trim().toLowerCase(); });

    var checkName = function () {
      var v = nameInput.value.trim();
      var text = !v ? 'Please enter a skill name.'
        : taken.indexOf(v.toLowerCase()) > -1 ? 'A skill with this name already exists.' : '';
      showError(nameInput, nameErr, text);
      return !text;
    };
    nameInput.addEventListener('input', function () { if (nameInput.getAttribute('aria-invalid') === 'true') checkName(); });
    skillForm.addEventListener('submit', function (e) {
      if (!checkName()) { e.preventDefault(); nameInput.focus(); return; }
      if (skillForm.hasAttribute('data-demo')) { e.preventDefault(); demo(skillForm); }
    });
  }

  /* ---------- 4. Decision form (Approve / Reject) ---------- */
  var decision = document.querySelector('[data-decision]');
  if (decision) {
    var note = decision.querySelector('[data-note]');
    var noteErr = decision.querySelector('[data-err-note]');
    note.addEventListener('input', function () { if (note.value.trim()) showError(note, noteErr, ''); });
    decision.addEventListener('submit', function (e) {
      var rejecting = e.submitter && e.submitter.value === 'reject';
      if (rejecting && !note.value.trim()) {
        e.preventDefault();
        showError(note, noteErr, 'Please give a reason before rejecting.');
        note.focus();
        return;
      }
      if (decision.hasAttribute('data-demo')) { e.preventDefault(); demo(decision); }
    });
  }

  /* ---------- Other demo forms (Deactivate / Reactivate pop-up) ---------- */
  document.querySelectorAll('form[data-demo]').forEach(function (form) {
    if (form === skillForm || form === decision) return;
    form.addEventListener('submit', function (e) { e.preventDefault(); demo(form); });
  });
})();