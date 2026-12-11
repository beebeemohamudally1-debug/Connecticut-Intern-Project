/* Material Quotations - Overview (admin).
   The search, stage and date filters and the pages are done by the server (static/js/admin_filters.js sends
   the form). admin_quotation_lists.js (loaded first) runs the pop-ups. */
(function () {
  // Opened from Material Quotation Details ("Review Receipts"): #rc-<id> opens that receipts pop-up
  var opened = location.hash && document.getElementById(location.hash.slice(1));
  if (opened && opened.tagName === 'DIALOG' && !opened.open) opened.showModal();
})();
