/* Customer and handyman pages: the back link returns to the page the user came from.

   The server already wrote a working link to the parent page (dashboard/navigation.py), which is what people
   get without JavaScript, in a new tab or from a bookmark. This script keeps the trail of pages opened in this
   tab and points the link at the one before, with its filters and page number.

   The trail never loops: opening a page that is already in it cuts everything after that page.
   Pages that are only a form are skipped, so Back never reopens a form that was already sent.
   The home page has no back link and starts a new trail. */
(function () {
    var link = document.querySelector('[data-back-link]');
    var key = 'hc-trail:' + (document.currentScript.getAttribute('data-user') || '');
    var LONGEST = 15;

    function read() {
        try { var t = JSON.parse(sessionStorage.getItem(key)); return Array.isArray(t) ? t : []; } catch (e) { return []; }
    }
    function write(trail) { try { sessionStorage.setItem(key, JSON.stringify(trail.slice(-LONGEST))); } catch (e) {} }

    function title() {      // "Customer · My invoices | HandyConnect" -> "My invoices"
        return document.title.split('|')[0].split('·').pop().trim().slice(0, 40);
    }
    function cameFromThisSite() {
        try { return new URL(document.referrer).origin === location.origin; } catch (e) { return false; }
    }

    var here = { path: location.pathname, query: location.search, title: title() };
    if (!link) { write([here]); return; }
    here.form = link.hasAttribute('data-back-form');

    var trail = read(), seen = -1;
    trail.forEach(function (page, i) { if (page.path === here.path) seen = i; });
    if (seen >= 0) trail = trail.slice(0, seen);
    else if (!cameFromThisSite()) trail = [];

    for (var i = trail.length - 1; i >= 0; i--) {
        if (trail[i].form) continue;
        link.href = trail[i].path + trail[i].query;
        link.textContent = '← Back to ' + (trail[i].title || 'the last page');
        break;
    }
    write(trail.concat(here));
})();
