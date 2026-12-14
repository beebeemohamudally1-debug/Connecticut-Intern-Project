/* ==========================================================
   HandyConnect - Administrator Dashboard
   1. Tabs (Recent Activities / Pending Tasks): one panel at a
      time. Works with the mouse and with the keyboard (Left and
      Right arrows, Home, End).
   2. Pending Tasks: the filter buttons and the pages are links (the
      server filters and pages). Their links end in #panel-pending, so
      the page opens on the Pending Tasks tab; #panel-activities on the
      Recent Activities tab.
   ========================================================== */
(function () {
  'use strict';

  function setup(tablist) {
    var tabs = Array.prototype.slice.call(tablist.querySelectorAll('[role="tab"]'));
    var panels = tabs.map(function (tab) {
      return document.getElementById(tab.getAttribute('aria-controls'));
    });

    function select(index, moveFocus) {
      tabs.forEach(function (tab, i) {
        var on = i === index;
        tab.setAttribute('aria-selected', on ? 'true' : 'false');
        tab.tabIndex = on ? 0 : -1;
        panels[i].hidden = !on;
      });
      if (moveFocus) { tabs[index].focus(); }
    }

    tabs.forEach(function (tab, i) {
      tab.addEventListener('click', function () { select(i, false); });

      tab.addEventListener('keydown', function (event) {
        var last = tabs.length - 1;
        var next = null;
        if (event.key === 'ArrowRight') { next = i === last ? 0 : i + 1; }
        if (event.key === 'ArrowLeft') { next = i === 0 ? last : i - 1; }
        if (event.key === 'Home') { next = 0; }
        if (event.key === 'End') { next = last; }
        if (next !== null) {
          event.preventDefault();
          select(next, true);
        }
      });
    });

    /* Start on the tab named in the address (#panel-pending), else the first */
    var start = panels.findIndex(function (p) { return p && '#' + p.id === location.hash; });
    select(start > -1 ? start : 0, false);
  }

  Array.prototype.forEach.call(document.querySelectorAll('[role="tablist"]'), setup);

})();