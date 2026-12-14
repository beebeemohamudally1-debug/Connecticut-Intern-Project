/* Monitor Work Progress - Work Evidence (section 5).
   The photographs are cut into pages by the server (accounts/paging.py, ?photos_page=). */

/* The Flag pop-up: open, close, check the reason, then send it to jobs:flag. */
(function () {
  var modal = document.getElementById('modal-flag');
  if (!modal) return;

  var form = modal.querySelector('[data-flag-form]');
  var reason = modal.querySelector('[data-reason]');
  var error = modal.querySelector('[data-error]');

  function open() { modal.showModal(); if (reason) reason.focus(); }

  document.querySelectorAll('[data-open="flag"]').forEach(function (btn) {
    btn.addEventListener('click', open);
  });

  // The Job Progress Details page links here with #flag to open the pop-up
  if (location.hash === '#flag') open();

  modal.querySelectorAll('[data-close]').forEach(function (btn) {
    btn.addEventListener('click', function () { modal.close(); });
  });

  // Clicking the dark area outside the pop-up also closes it
  modal.addEventListener('click', function (e) { if (e.target === modal) modal.close(); });

  if (reason) {
    reason.addEventListener('input', function () {
      error.hidden = true;
      reason.removeAttribute('aria-invalid');
    });
  }

  form.addEventListener('submit', function (e) {
    // A reason is required to flag (the backend checks it too)
    if (reason && !reason.value.trim()) {
      e.preventDefault();
      error.hidden = false;
      reason.setAttribute('aria-invalid', 'true');
      reason.focus();
      return;
    }
  });
})();
