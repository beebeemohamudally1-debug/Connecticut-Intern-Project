/* Admin pages: change pages and filters without reloading the whole page.
   The server still does the searching, filtering and pages (accounts/paging.py). This script only
   asks for the new page in the background and swaps the page content (main), so the sidebar,
   top bar and the rest of the screen stay still instead of flashing.

   - Used for links that stay on the same page (page numbers, tabs such as ?show= or ?tasks=,
     Clear Filters) and for the filter forms (admin_filters.js calls hcSwap.go).
   - The address bar is updated, so refresh, bookmarks and the browser's Back button still work.
   - After the swap, the page's own scripts run again on the new content (the pop-ups, buttons,
     back links...), the same as after a normal page load.
   - Lists keep their shape from one page to the next: same column widths, same height (see steady).
   - Inside a pop-up or a tab panel, only that pop-up or panel is updated (see update), so it does not flicker.
   - If anything goes wrong (another page, an error, no fetch), the page simply loads as before. */
(function () {
  var main = document.getElementById('main');
  if (!main || !window.fetch || !window.DOMParser || !history.pushState) return;

  var busy = 0;          // number of the latest request, so an older answer is ignored

  /* The scripts that come after this one (admin_back.js and the page's own scripts) */
  function laterScripts(doc) {
    var all = Array.prototype.slice.call(doc.querySelectorAll('script[src]'));
    var at = all.findIndex(function (s) { return /admin_swap\.js/.test(s.getAttribute('src')); });
    return at < 0 ? [] : all.slice(at + 1).map(function (s) { return s.getAttribute('src'); });
  }

  function runScripts(list) {
    return list.reduce(function (done, src) {
      return done.then(function () {
        return new Promise(function (resolve) {
          var s = document.createElement('script');
          s.src = src;
          s.onload = s.onerror = function () { s.remove(); resolve(); };
          document.body.appendChild(s);
        });
      });
    }, Promise.resolve());
  }

  /* Lists with page numbers keep the same shape on every page, so nothing moves about:
     - table columns keep the widths they had the first time the list was shown (kept for this tab);
     - a last page with fewer rows gets invisible rows, so the list and the page numbers stay put.
     This runs when the page loads and after each swap. */
  function heads(table) {
    var row = table.tHead && table.tHead.rows[0];
    return row ? Array.prototype.slice.call(row.cells) : [];
  }

  function listFor(foot) {                     // the rows the page numbers belong to
    for (var up = foot.parentElement; up && up !== document.body; up = up.parentElement) {
      var found = Array.prototype.filter.call(up.querySelectorAll('tbody, ul, ol'), function (el) {
        return !el.closest('.pg-foot, nav') && el.children.length &&
          (el.compareDocumentPosition(foot) & Node.DOCUMENT_POSITION_FOLLOWING);
      }).filter(function (el, i, all) {
        return !all.some(function (other) { return other !== el && other.contains(el); });
      });
      if (found.length) return found[found.length - 1];
    }
    return null;
  }

  function keepColumns(table, again) {
    var cells = heads(table);
    if (!cells.length) return;
    var key = 'hc-cols2:' + location.pathname + ':' + cells.map(function (c) { return c.textContent.trim(); }).join('|');
    var widths = null;
    try { widths = JSON.parse(sessionStorage.getItem(key) || 'null'); } catch (e) {}
    if (!widths || widths.length !== cells.length) {
      var total = table.getBoundingClientRect().width;
      if (!total) return;                       // hidden (a closed pop-up): measured when it opens
      widths = cells.map(function (c) { return +(c.getBoundingClientRect().width / total * 100).toFixed(2); });
      try { sessionStorage.setItem(key, JSON.stringify(widths)); } catch (e) {}
    }
    table.style.tableLayout = 'fixed';
    cells.forEach(function (c, i) { c.style.width = widths[i] + '%'; });
    // The widths were measured on rows with fewer buttons (e.g. a list opened on Approved, then All): measure again
    if (!again && Array.prototype.some.call(table.querySelectorAll('.ra-row'), function (row) {
      return row.getBoundingClientRect().right > row.parentElement.getBoundingClientRect().right + 1;
    })) {
      table.style.tableLayout = '';
      cells.forEach(function (c) { c.style.width = ''; });
      try { sessionStorage.removeItem(key); } catch (e) {}
      keepColumns(table, true);
    }
  }

  function fillRows(list, size) {
    var rows = Array.prototype.filter.call(list.children, function (r) {   // rows shown on this page
      return !r.classList.contains('pg-fill') && getComputedStyle(r).display !== 'none';
    });
    for (var i = rows.length; i < size && rows.length; i++) {
      var copy = rows[0].cloneNode(true);
      copy.classList.add('pg-fill');
      copy.setAttribute('aria-hidden', 'true');
      copy.setAttribute('inert', '');
      copy.style.visibility = 'hidden';
      [copy].concat(Array.prototype.slice.call(copy.querySelectorAll('[id], [name], [data-open], [data-item]'))).forEach(function (el) {
        el.removeAttribute('id'); el.removeAttribute('name'); el.removeAttribute('data-open'); el.removeAttribute('data-item');
      });
      list.appendChild(copy);
    }
  }

  function steady() {
    main.querySelectorAll('.pg-foot').forEach(function (foot) {
      var list = listFor(foot);
      if (!list) return;
      if (list.tagName === 'TBODY') keepColumns(list.parentElement);
      var size = parseInt(foot.dataset.perPage, 10);
      if (size && foot.querySelector('.pg-pages')) fillRows(list, size);
    });
  }
  window.hcSteady = steady;
  steady();

  /* A page number or filter clicked inside a pop-up (Job History) or a tab panel (Dashboard) only
     updates that pop-up or panel, and keeps the elements that did not change. The pop-up stays open,
     the tab stays selected and nothing else on the screen is touched, so nothing flickers.
     The state the page's scripts set (open, hidden, selected tab, column widths) is kept. */
  var KEEP = { open: 1, hidden: 1, 'aria-selected': 1, tabindex: 1, style: 1, inert: 1, 'aria-hidden': 1 };

  function syncAttributes(live, next) {
    Array.prototype.slice.call(live.attributes).forEach(function (a) {
      if (!KEEP[a.name] && !next.hasAttribute(a.name)) live.removeAttribute(a.name);
    });
    Array.prototype.forEach.call(next.attributes, function (a) {
      if (!KEEP[a.name] && live.getAttribute(a.name) !== a.value) live.setAttribute(a.name, a.value);
    });
  }

  function update(live, next) {                 // make live look like next, changing as little as possible
    var a = live.childNodes, b = next.childNodes;
    if (/^(TBODY|UL|OL)$/.test(live.tagName) || a.length !== b.length) {     // rows: take the new ones
      live.replaceChildren.apply(live, Array.prototype.map.call(b, function (n) { return document.importNode(n, true); }));
      return;
    }
    for (var i = 0; i < b.length; i++) {
      var x = a[i], y = b[i];
      if (x.nodeType !== y.nodeType || (x.nodeType === 1 && x.tagName !== y.tagName)) {
        live.replaceChild(document.importNode(y, true), x);
      } else if (x.nodeType === 3 || x.nodeType === 8) {
        if (x.nodeValue !== y.nodeValue) x.nodeValue = y.nodeValue;
      } else if (x.nodeType === 1) {
        syncAttributes(x, y);
        update(x, y);
      }
    }
  }

  /* The new page's content goes in, but the style sheets the page already has stay where they are. Replacing
     them made the browser load them again: the page flashed without its styles, and the columns were measured
     at that moment. */
  function putContent(next) {
    var kept = Array.prototype.filter.call(main.children, function (el) { return el.matches('link[rel="stylesheet"]'); });
    var have = kept.map(function (el) { return el.getAttribute('href'); });
    var box = document.createElement('div');
    box.innerHTML = next.innerHTML;
    box.querySelectorAll('link[rel="stylesheet"]').forEach(function (el) {
      if (have.indexOf(el.getAttribute('href')) >= 0) el.remove();
    });
    Array.prototype.slice.call(main.childNodes).forEach(function (node) {
      if (kept.indexOf(node) < 0) node.remove();
    });
    while (box.firstChild) main.appendChild(box.firstChild);
  }

  function regionFor(origin, doc) {
    var region = origin && origin.closest && origin.closest('dialog[id], [role="tabpanel"][id]');
    if (!region || !main.contains(region)) return null;
    var next = doc.getElementById(region.id);
    return next ? { live: region, next: next } : null;
  }

  function samePage(url) {
    return url.origin === location.origin && url.pathname === location.pathname;
  }

  function text(doc, sel) {
    var el = doc.querySelector(sel);
    return el ? el.textContent.replace(/\s+/g, ' ').trim() : '';
  }

  function go(href, push, origin) {
    var url = new URL(href, location.href);
    if (!samePage(url)) { location.href = url.href; return; }
    var mine = ++busy;
    main.setAttribute('aria-busy', 'true');

    // the search box the admin may still be typing in
    var typing = document.activeElement;
    var typed = typing && typing.matches && typing.matches('form[data-filters] input[type="search"]')
      ? { name: typing.name, value: typing.value } : null;

    fetch(url.href, { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } })
      .then(function (res) {
        var type = res.headers.get('Content-Type') || '';
        if (!res.ok || type.indexOf('text/html') < 0 || !samePage(new URL(res.url))) throw new Error('the answer was not this page (' + res.status + ')');
        return res.text();
      })
      .then(function (html) {
        if (mine !== busy) return;
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var next = doc.getElementById('main');
        // a different page around the content (title in the top bar, sidebar): load it normally
        if (!next || text(doc, '.crumb') !== text(document, '.crumb')) throw new Error('the new page has a different top bar');

        if (push) history.pushState({ hcSwap: true }, '', url.href);
        var y = window.scrollY;
        document.title = doc.title;

        var part = regionFor(origin, doc);
        if (part) {
          var before = part.live.getBoundingClientRect().height;
          update(part.live, part.next);
          steady();
          // a tab panel keeps at least the height it had, so a filter with fewer tasks does not pull the page up
          if (part.live.getAttribute('role') === 'tabpanel' && part.live.getBoundingClientRect().height < before) {
            part.live.style.minHeight = before + 'px';
          }
          window.scrollTo(0, y);
          main.removeAttribute('aria-busy');
          return;
        }

        putContent(next);
        steady();
        window.scrollTo(0, y);
        main.removeAttribute('aria-busy');

        return runScripts(laterScripts(document)).then(function () {
          if (!typed) return;
          var box = main.querySelector('form[data-filters] input[type="search"][name="' + typed.name + '"]');
          if (!box) return;
          var end = typed.value.length;
          box.focus();
          if (box.value !== typed.value) {          // the admin kept typing while the page was coming
            box.value = typed.value;
            box.dispatchEvent(new Event('input', { bubbles: true }));
          }
          try { box.setSelectionRange(end, end); } catch (e) {}
        });
      })
      .catch(function (error) {
        if (window.console) console.warn('Page change without reload did not work, loading the page:', error);
        if (mine === busy) location.href = url.href;
      });
  }

  window.hcSwap = { go: function (href) { go(href, true); } };

  /* Links in the page that stay on the same page */
  main.addEventListener('click', function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var a = e.target.closest('a[href]');
    if (!a || !main.contains(a) || a.target || a.hasAttribute('download')) return;
    var href = a.getAttribute('href');
    if (!href || href.charAt(0) === '#') return;
    var url = new URL(a.href);
    if (!samePage(url) || (url.search === location.search && url.hash)) return;   // only a jump in the page
    e.preventDefault();
    go(url.href, true, a);
  });

  /* Browser Back / Forward between these pages */
  history.replaceState({ hcSwap: true }, '', location.href);
  window.addEventListener('popstate', function (e) {
    if (e.state && e.state.hcSwap) go(location.href, false);
  });
})();
