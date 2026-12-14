/* Reports - Job Summary Report (admin).
   The server sends one page of rows to show on screen (the others are marked is-off), and the preview
   and paper show every row. */
(function () {
  var root = document.documentElement;
  // Preview: the report as it will print. Print: the same layout on paper.
  var previewing = false;
  function setPreview(on) {
    previewing = on;
    root.classList.toggle('rp-preview', on);
    window.scrollTo(0, 0);
  }
  document.querySelectorAll('[data-preview]').forEach(function (b) {
    b.addEventListener('click', function () { setPreview(true); });
  });
  document.querySelectorAll('[data-close-preview]').forEach(function (b) {
    b.addEventListener('click', function () { setPreview(false); });
  });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && previewing) setPreview(false); });
  document.querySelectorAll('[data-print]').forEach(function (b) {
    b.addEventListener('click', function () { window.print(); });
  });
  // Printing from the browser menu (Ctrl+P) uses the same clean layout
  window.addEventListener('beforeprint', function () { root.classList.add('rp-preview'); });
  window.addEventListener('afterprint', function () { if (!previewing) root.classList.remove('rp-preview'); });
})();