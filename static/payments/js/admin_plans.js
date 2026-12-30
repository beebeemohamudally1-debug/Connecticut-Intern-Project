/* Manage plans (admin).
   1. "Switch off" asks first, in a pop-up that says how many handymen are on the plan.
   2. Add / edit: the card on the right follows what is typed.
   The listeners are on the document, because admin_swap.js can replace the page's content. */
(function () {
  'use strict';

  /* ---------- 1. Switch off ---------- */
  var waiting = null;                                   // the form that waits for an answer

  document.addEventListener('submit', function (event) {
    var form = event.target;
    var name = form.getAttribute && form.getAttribute('data-plan-off');
    var dialog = document.getElementById('plan-off');
    if (!name || !dialog || !dialog.showModal) return;  // no pop-up in this browser: just send it
    event.preventDefault();
    waiting = form;
    var count = Number(form.getAttribute('data-subscribers')) || 0;
    dialog.querySelector('[data-name]').textContent = name;
    dialog.querySelector('[data-keep]').hidden = count === 0;
    dialog.querySelector('[data-count]').textContent = count + (count === 1 ? ' handyman' : ' handymen');
    dialog.showModal();
    dialog.querySelector('[data-close]').focus();       // the safe answer first
  });

  document.addEventListener('click', function (event) {
    var dialog = document.getElementById('plan-off');
    if (!dialog || !dialog.open) return;
    if (event.target === dialog || event.target.closest('[data-close]')) {
      dialog.close();                                   // the browser gives the focus back to the button
    } else if (event.target.closest('[data-confirm]') && waiting) {
      event.target.disabled = true;
      waiting.submit();                                 // does not fire "submit" again
    }
  });

  /* ---------- 2. Live preview ---------- */
  var money = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

  function lengthText(months) {
    var years = months / 12;
    if (months % 12 === 0) return years + (years === 1 ? ' year' : ' years');
    return months + (months === 1 ? ' month' : ' months');
  }

  function update(form) {
    var card = document.querySelector('[data-preview]');
    if (!card) return;
    var value = function (name) { return form.elements[name].value.trim(); };
    var set = function (key, text) { card.querySelector('[data-p-' + key + ']').textContent = text; };
    var price = parseFloat(value('price')) || 0;
    var months = parseInt(value('months'), 10) || 0;
    set('name', value('name') || 'Plan name');
    set('price', money.format(price));
    set('length', months > 0 ? lengthText(months) : 'Length');
    set('month', money.format(months > 0 ? price / months : 0));
    set('desc', value('description'));

    var saving = card.querySelector('[data-p-saving]');
    var basePrice = parseFloat(card.dataset.basePrice) || 0, baseMonths = parseInt(card.dataset.baseMonths, 10) || 0;
    var less = baseMonths && months > baseMonths && price > 0 ? basePrice / baseMonths * months - price : 0;
    saving.hidden = less < 0.01;
    var full = basePrice / baseMonths * months;           // rounded like payments/plans.py saving_percent
    if (!saving.hidden) saving.textContent = 'Saves MUR ' + money.format(less) + ' (' + Math.round(less * 100 / full) + '%)';
  }

  document.addEventListener('input', function (event) {
    var form = event.target.closest('[data-plan-form]');
    if (form) update(form);
  });

  document.addEventListener('submit', function (event) {        // one click, one plan
    var button = event.target.querySelector && event.target.querySelector('[data-once]');
    if (button) setTimeout(function () { button.disabled = true; }, 0);
  });
  window.addEventListener('pageshow', function () {             // back on the page: the button works again
    document.querySelectorAll('[data-once]').forEach(function (button) { button.disabled = false; });
    var form = document.querySelector('[data-plan-form]');
    if (form) update(form);
  });
})();
