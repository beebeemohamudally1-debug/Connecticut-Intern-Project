/* Billing page: "Are you sure?" pop-ups for choosing a plan and for cancelling, and the Copy button. */
(function () {
  'use strict';
  var waiting = null;                                           // the form that waits for an answer

  document.querySelectorAll('form[data-ask]').forEach(function (form) {
    var dialog = document.getElementById('ask-' + form.dataset.ask);
    if (!dialog || !dialog.showModal) return;                   // an old browser: the form is sent directly
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      waiting = form;
      if (form.dataset.ask === 'plan') {
        dialog.querySelector('[data-plan-verb]').textContent = form.dataset.verb;
        dialog.querySelector('[data-plan-name]').textContent = form.dataset.plan;
        dialog.querySelector('[data-plan-price]').textContent = form.dataset.price;
      }
      dialog.showModal();                                       // Escape closes it and gives the focus back
      dialog.querySelector('[data-close]').focus();
    });
  });

  document.querySelectorAll('dialog.bl-modal').forEach(function (dialog) {
    dialog.addEventListener('click', function (event) {
      if (event.target === dialog || event.target.closest('[data-close]')) dialog.close();
      else if (event.target.closest('[data-confirm]') && waiting) {
        event.target.closest('[data-confirm]').disabled = true; // one click, one invoice
        waiting.submit();
      }
    });
  });
  window.addEventListener('pageshow', function () {
    document.querySelectorAll('[data-confirm]').forEach(function (button) { button.disabled = false; });
  });

  var toast = document.querySelector('[data-toast]'), timer;
  function say(text) {
    toast.textContent = text;
    toast.classList.add('is-on');
    clearTimeout(timer);
    timer = setTimeout(function () { toast.classList.remove('is-on'); }, 2200);
  }
  document.querySelectorAll('[data-copy]').forEach(function (button) {
    if (!navigator.clipboard) return;                           // the button stays hidden
    button.hidden = false;
    button.addEventListener('click', function () {
      navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent.trim())
        .then(function () { say('Reference copied'); }, function () { say('Could not copy. Select the text instead.'); });
    });
  });
})();
