/* Handyman portal: the sidebar as a drawer on phones and tablets (below 1024px).
   The menu button opens it. The close button, the dark layer, Escape or following a link closes it.
   While it is open the page behind does not scroll and Tab stays inside the menu. */
(function () {
    var button = document.querySelector('[data-nav-open]');
    var scrim = document.querySelector('[data-nav-scrim]');
    var sidebar = document.querySelector('.layout > .sidebar');
    if (!button || !sidebar) return;

    var wide = window.matchMedia('(min-width:1024px)');
    if (!sidebar.id) sidebar.id = 'handyman-menu';
    button.setAttribute('aria-controls', sidebar.id);

    var close = document.createElement('button');
    close.type = 'button';
    close.className = 'nav-close';
    close.setAttribute('aria-label', 'Close menu');
    close.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>';
    sidebar.insertBefore(close, sidebar.firstChild);

    function isOpen() { return document.body.classList.contains('nav-is-open'); }

    function setOpen(open, keepFocus) {
        if (open === isOpen()) return;
        document.body.classList.toggle('nav-is-open', open);
        button.setAttribute('aria-expanded', String(open));
        if (keepFocus) return;
        (open ? close : button).focus();
    }

    button.addEventListener('click', function () { setOpen(true); });
    close.addEventListener('click', function () { setOpen(false); });
    if (scrim) scrim.addEventListener('click', function () { setOpen(false); });
    sidebar.addEventListener('click', function (e) { if (e.target.closest('a')) setOpen(false, true); });

    document.addEventListener('keydown', function (e) {
        if (!isOpen()) return;
        if (e.key === 'Escape') { setOpen(false); return; }
        if (e.key !== 'Tab') return;
        var items = sidebar.querySelectorAll('a[href], button');
        var first = items[0], last = items[items.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });

    wide.addEventListener('change', function () { if (wide.matches) setOpen(false, true); });
    window.addEventListener('pageshow', function (e) { if (e.persisted) setOpen(false, true); });   // browser Back
})();
