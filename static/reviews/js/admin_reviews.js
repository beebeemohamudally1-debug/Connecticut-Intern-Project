/* Private Feedback (admin).
   List: the search, date filter and pages are done by the server (static/js/admin_filters.js sends the form).
   Details: the Approve and Reject confirmation pop-ups. */
(function () {
  // Details: confirmation pop-ups
  document.querySelectorAll('[data-open]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var d = document.getElementById(btn.dataset.open);
      if (d) d.showModal();
    });
  });
  document.querySelectorAll('.rv-modal').forEach(function (d) {
    d.querySelectorAll('[data-close]').forEach(function (b) { b.addEventListener('click', function () { d.close(); }); });
    d.addEventListener('click', function (e) { if (e.target === d) d.close(); });
  });
  // Reopen the assessment dialog after server-side validation fails.
  var invalidDialog = document.querySelector('.rv-modal[data-reopen]');

  if (invalidDialog && !invalidDialog.open) {
    invalidDialog.showModal();
  }
})();