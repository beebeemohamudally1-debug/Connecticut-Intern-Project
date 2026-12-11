/* Manage Service Requests (FR-A-4).
   1. List: the search, filters and pages are done by the server (static/js/admin_filters.js sends the form).
   2. Details: pop-ups ([data-open] opens, [data-close] closes; "?response=1" opens the
      handyman's answer straight away) and the demo forms (form[data-demo]: nothing is saved yet).
      BACKEND: remove data-demo from a form once its view exists. */
(function () {
  /* ---------- 2. Details: pop-ups and demo forms ---------- */
  document.querySelectorAll('[data-open]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var from = btn.closest('dialog');
      if (from) from.close();             // a button inside a pop-up opens the next one
      var d = document.getElementById(btn.dataset.open);
      if (d) d.showModal();
    });
  });
  document.querySelectorAll('.ql-modal').forEach(function (d) {
    d.querySelectorAll('[data-close]:not([data-open])').forEach(function (b) {
      b.addEventListener('click', function () { d.close(); });
    });
    d.addEventListener('click', function (e) { if (e.target === d) d.close(); });
  });
  var auto = document.querySelector('[data-auto-open]');
  if (auto) {
    auto.showModal();
    history.replaceState(null, '', location.pathname);
  }

  var msg = document.querySelector('[data-demo-msg]');
  document.querySelectorAll('form[data-demo]').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var d = form.closest('dialog');
      if (d) d.close();
      if (msg) { msg.firstElementChild.textContent = form.getAttribute('data-demo'); msg.hidden = false; }
    });
  });
})();