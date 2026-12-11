/* Appointments (admin).
   1. Manage Appointments: the type tabs, search, filters and pages are done by the server
      (static/js/admin_filters.js sends the form).
   2. Schedule / Reschedule: checks the chosen handyman, date and slot against the confirmed bookings
      sent by the view, and shows the result before the form is sent (the server checks again).
   3. Confirm / Cancel pop-ups (form[data-demo]): nothing is saved yet, so they close and show a demo
      message. BACKEND: remove data-demo from the form once its view exists.
   Pop-ups ([data-open], .ql-modal) are run by payments/js/admin_quotation_lists.js. */
(function () {
  /* ---------- 2. Schedule / Reschedule: live availability ---------- */
  var slotForm = document.querySelector('[data-slot-form]');
  if (slotForm) {
    var busy = JSON.parse(document.getElementById('busy-data').textContent);
    var who = slotForm.querySelector('[name="handyman"]');
    var fixed = slotForm.dataset.handyman;
    var day = slotForm.querySelector('[name="date"]');
    var slot = slotForm.querySelector('[name="slot"]');
    var out = slotForm.querySelector('[data-availability]');

    function check() {
      var h = who ? who.value : fixed;
      if (!h || !day.value || !slot.value) {
        out.textContent = 'Choose the date and slot to check availability.';
        out.className = 'ap-avail';
        return;
      }
      var clash = busy.filter(function (b) { return String(b.handyman) === String(h) && b.date === day.value && b.slot === slot.value; })[0];
      out.textContent = clash ? 'Not available: ' + clash.ref + ' is already confirmed in this slot.' : 'Available: no confirmed booking in this slot.';
      out.className = 'ap-avail ' + (clash ? 'is-busy' : 'is-free');
    }
    [who, day, slot].forEach(function (el) { if (el) el.addEventListener('change', check); });
    check();
  }

  /* Request picker on the Schedule page: load the chosen request */
  var picker = document.querySelector('[data-request-picker]');
  if (picker) picker.addEventListener('change', function () { if (picker.value) picker.form.submit(); });

  /* ---------- 3. Demo pop-up forms (no backend view yet) ---------- */
  var msg = document.querySelector('[data-demo-msg]');
  Array.prototype.forEach.call(document.querySelectorAll('form[data-demo]'), function (form) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var dlg = form.closest('dialog');
      if (dlg) dlg.close();
      if (msg) { msg.firstElementChild.textContent = form.getAttribute('data-demo'); msg.hidden = false; }
      var next = document.getElementById(form.getAttribute('data-demo-next') || '');
      if (next) next.showModal();
    });
  });
})();