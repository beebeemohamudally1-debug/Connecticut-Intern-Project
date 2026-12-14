/* Admin list pages: the search and filter form (form[data-filters], method get).
   The server does the searching, filtering and pages (accounts/paging.py), so this only sends the form:
   - a select or date box sends it as soon as it changes (empty fields are left out of the address);
   - the search box sends it when the admin stops typing for a moment (or presses Enter);
   - the new list comes in without a full reload (admin_swap.js), and the search box keeps the focus.
   Clear Filters is a plain link to the page with nothing in the address.
   Rows linked from another page (#est-12, #mr-3, #rc-3) that are not on this page: the page is opened
   again with ?find=..., which shows the page that holds that row, and its pop-up opens as usual. */
(function () {
  document.querySelectorAll('form[data-filters]').forEach(function (form) {
    // empty fields stay out of the address (?status=paid, not ?q=&customer=&status=paid)
    function send() {
      if (window.hcSwap) {                                         // admin_swap.js: no full reload
        var query = new URLSearchParams();
        Array.prototype.forEach.call(form.elements, function (el) { if (el.name && el.value) query.append(el.name, el.value); });
        var path = form.getAttribute('action') || location.pathname;
        window.hcSwap.go(path + (query.toString() ? '?' + query : ''));
        return;
      }
      Array.prototype.forEach.call(form.elements, function (el) { if (el.name && !el.value) el.disabled = true; });
      form.submit();
    }
    form.addEventListener('submit', function (e) { e.preventDefault(); send(); });
    window.addEventListener('pageshow', function () {           // coming back with the browser's Back button
      Array.prototype.forEach.call(form.elements, function (el) { el.disabled = false; });
    });
    form.querySelectorAll('select, input[type="date"]').forEach(function (field) {
      field.addEventListener('change', send);
    });
    var search = form.querySelector('input[type="search"]');
    if (!search) return;
    var timer = null;
    search.addEventListener('input', function () {
      clearTimeout(timer);
      timer = setTimeout(send, 600);
    });
    if (search.value) {
      search.focus();
      var end = search.value.length;
      try { search.setSelectionRange(end, end); } catch (e) {}
    }
  });

  var hash = location.hash.slice(1);
  if (/^(est|mr|rc)-\d+$/.test(hash) && !document.getElementById(hash) && document.querySelector('form[data-filters]')
      && new URLSearchParams(location.search).get('find') !== hash) {
    location.replace(location.pathname + '?find=' + hash + '#' + hash);
  }
})();
