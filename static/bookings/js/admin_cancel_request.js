/* Cancel and refund: show what happens for the chosen answer to "Who is cancelling?" only. */
(function () {
  var radios = document.querySelectorAll('input[name="asked"]');
  var plans = document.querySelectorAll('[data-asked]');
  var hint = document.querySelector('[data-asked-hint]');
  function show() {
    var chosen = document.querySelector('input[name="asked"]:checked');
    plans.forEach(function (p) { p.hidden = !chosen || p.dataset.asked !== chosen.value; });
    if (hint) hint.hidden = !!chosen;
  }
  radios.forEach(function (r) { r.addEventListener('change', show); });
  show();
})();
