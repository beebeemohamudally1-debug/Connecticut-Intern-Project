/* Customer Details, Handyman Profile and Registration Verification.
   - Buttons with data-open open the pop-up with that name.
   - Buttons with data-close close it.
   - Confirm and Approve/Reject only show a demo message for now.
   - #history (or #<name>) in the address opens that pop-up: the Job History page links end in #history.
   The lists are cut into pages by the server (accounts/paging.py). */
(function () {
  var demo = document.querySelector('[data-demo]');

  function say(text) {
    if (!demo) return;
    demo.textContent = text;
    demo.hidden = false;
  }

  document.querySelectorAll('[data-open]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var box = document.getElementById('modal-' + btn.dataset.open);
      if (box) box.showModal();
    });
  });

  document.querySelectorAll('dialog [data-close]').forEach(function (btn) {
    btn.addEventListener('click', function () { btn.closest('dialog').close(); });
  });

  // Clicking the dark area outside the pop-up also closes it
  document.querySelectorAll('dialog').forEach(function (box) {
    box.addEventListener('click', function (e) { if (e.target === box) box.close(); });
  });

  document.querySelectorAll('dialog [data-confirm]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      btn.closest('dialog').close();
      say('Account ' + btn.dataset.confirm + ' (frontend demo only, nothing is saved yet).');
    });
  });

  document.querySelectorAll('[data-decide]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      say('Registration ' + btn.dataset.decide + ' (frontend demo only, nothing is saved yet).');
    });
  });

  // A page link of the Job History pop-up comes back with #history: open it again
  var linked = location.hash && document.getElementById('modal-' + location.hash.slice(1));
  if (linked && linked.tagName === 'DIALOG') linked.showModal();
})();