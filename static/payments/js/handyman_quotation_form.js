/* Service Quotation and Additional Material Quotation forms.
   The browser previews the totals; the server validates
   and recalculates all amounts when saving. */

(function () {
  'use strict';

  var form = document.querySelector('[data-quote-form]');
  if (!form) return;

  var rows = form.querySelector('[data-rows]');
  var template = document.querySelector('[data-row-template]');
  var feePercent = parseFloat(form.getAttribute('data-fee')) || 0;
  var labourInput = form.querySelector('[name="labour_amount"]');
  var hoursInput = form.querySelector('[name="estimated_hours"]');
  var rateLine = form.querySelector('[data-rate]');
  var base = parseFloat(form.getAttribute('data-base'));
  var onSite = form.getAttribute('data-on-site') === 'true';

  function num(input) {
    var value = parseFloat(input && input.value);
    return isNaN(value) ? 0 : value;
  }

  function money(value) {
    return 'MUR ' + value.toLocaleString('en-US', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2
    });
  }

  function round2(value) {
    return Math.round(value * 100) / 100;
  }

  function update() {
    var materials = 0;

    rows.querySelectorAll('[data-row]').forEach(function (row) {
      var qty = num(row.querySelector('[name="material_quantity"]'));
      var price = num(row.querySelector('[name="material_unit_price"]'));
      var total = round2(qty * price);

      row.querySelector('[data-row-total]').textContent =
        qty && price ? money(total) : '-';

      materials += total;
    });

    var labour = round2(num(labourInput));
    var fee = round2(labour * feePercent / 100);

    var set = function (key, value) {
      var el = form.querySelector('[data-sum="' + key + '"]');

      if (el) {
        el.textContent = money(value);
      }
    };

    set('labour', labour);
    set('fee', fee);

    if (rateLine) {
      var hours = num(hoursInput);
      rateLine.hidden = !(labour > 0 && hours > 0);
      if (!rateLine.hidden) rateLine.querySelector('[data-rate-value]').textContent = money(labour / hours);
    }

    if (onSite && !isNaN(base)) {
      var newTotal = round2(base + materials);

      set('materials', newTotal);
      set('more', Math.max(round2(materials), 0));
      set('total', newTotal);

    } else {
      set('materials', round2(materials));
      set('total', round2(labour + fee + materials));

      if (!isNaN(base)) {
        set('more', Math.max(round2(materials - base), 0));
      }
    }
  }

  form.querySelector('[data-add]').addEventListener('click', function () {
    rows.appendChild(template.content.cloneNode(true));

    var last = rows.querySelector(
      '[data-row]:last-child [name="material_description"]'
    );

    if (last) last.focus();

    update();
  });

  rows.addEventListener('click', function (event) {
    var button = event.target.closest('[data-remove]');

    if (!button) return;

    var row = button.closest('[data-row]');

    if (rows.querySelectorAll('[data-row]').length > 1) {
      row.remove();
    } else {
      row.querySelectorAll('input').forEach(function (input) {
        input.value = '';
      });
    }

    update();
  });

  /* Items the customer supplies: add and remove rows, no prices */
  var supplies = form.querySelector('[data-supply-rows]');
  if (supplies) {
    var clear = function (row) { row.querySelectorAll('input').forEach(function (input) { input.value = ''; }); };
    form.querySelector('[data-add-supply]').addEventListener('click', function () {
      var row = supplies.querySelector('[data-row]').cloneNode(true);
      clear(row);
      supplies.appendChild(row);
      row.querySelector('input').focus();
    });
    supplies.addEventListener('click', function (event) {
      var button = event.target.closest('[data-remove]');
      if (!button) return;
      var row = button.closest('[data-row]');
      if (supplies.querySelectorAll('[data-row]').length > 1) row.remove(); else clear(row);
    });
  }

  form.addEventListener('input', update);

  update();
})();