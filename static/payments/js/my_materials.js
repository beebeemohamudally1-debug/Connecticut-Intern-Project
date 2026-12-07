/* My Materials (handyman): "All receipts uploaded" asks first in the site's own pop-up.
   The button sits in its form; Yes sends that form, Cancel or a click outside closes the pop-up. */
(function () {
  var dialog = document.getElementById('hq-done-dialog');
  if (!dialog) return;
  var form = null;
  document.querySelectorAll('[data-done-form] button[type=submit]').forEach(function (btn) {
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      form = btn.form;
      dialog.querySelector('[data-ref]').textContent = form.dataset.ref || 'this request';
      dialog.showModal();
    });
  });
  dialog.querySelector('[data-no]').addEventListener('click', function () { dialog.close(); });
  dialog.addEventListener('click', function (e) { if (e.target === dialog) dialog.close(); });
  dialog.querySelector('[data-yes]').addEventListener('click', function () {
    if (!form) return;
    this.disabled = true;
    this.textContent = 'Sending…';
    form.submit();
  });
})();
