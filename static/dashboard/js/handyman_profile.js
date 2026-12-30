/* My profile (handyman): tabs, the skill request form, the photo preview and the character counter.
   Everything is saved by the form itself, so the page also works without this script. */
(function () {
    /* ---------- tabs: links that switch without reloading; the address keeps the open tab ---------- */
    var tabs = Array.prototype.slice.call(document.querySelectorAll('[data-profile-tabs] [role="tab"]'));

    function show(tab, focus) {
        tabs.forEach(function (t) {
            var on = t === tab;
            t.classList.toggle('active', on);
            t.setAttribute('aria-selected', String(on));
            t.tabIndex = on ? 0 : -1;
            document.getElementById(t.getAttribute('aria-controls')).hidden = !on;
        });
        history.replaceState(null, '', tab.getAttribute('href'));
        if (focus) tab.focus();
    }
    tabs.forEach(function (t, i) {
        t.tabIndex = t.classList.contains('active') ? 0 : -1;
        t.addEventListener('click', function (e) {
            if (e.ctrlKey || e.metaKey || e.shiftKey) return;        // open in a new tab as usual
            e.preventDefault();
            show(t);
        });
        t.addEventListener('keydown', function (e) {
            var step = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
            if (!step) return;
            e.preventDefault();
            show(tabs[(i + step + tabs.length) % tabs.length], true);
        });
    });
    /* old links end in #skills, #history or #plan */
    var old = document.getElementById('t-' + location.hash.slice(1));
    if (old && tabs.indexOf(old) >= 0) show(old);

    /* one click, one request; the button comes back if the user returns with the browser's Back button */
    function sendOnce(form, waiting) {
        var button = form.querySelector('button[type="submit"]'), label = button.textContent;
        form.addEventListener('submit', function () { setTimeout(function () { button.disabled = true; button.textContent = waiting; }, 0); });
        window.addEventListener('pageshow', function () { button.disabled = false; button.textContent = label; });
    }

    /* ---------- skill request: the name and category are only needed for a skill that is not in the list ---------- */
    var pick = document.getElementById('s-pick');
    if (pick) {
        var own = document.getElementById('s-custom-wrap');
        var ownFields = function () { own.hidden = pick.value !== 'custom'; };
        pick.addEventListener('change', function () { ownFields(); if (!own.hidden) document.getElementById('s-custom').focus(); });
        window.addEventListener('pageshow', ownFields);
        ownFields();
        sendOnce(document.getElementById('s-form'), 'Sending…');
    }

    /* ---------- profile form ---------- */
    var form = document.getElementById('p-form');
    if (!form) return;
    var bio = document.getElementById('id_bio'), count = document.getElementById('about-n');
    var file = document.getElementById('id_new_photo'), remove = document.getElementById('id_remove_photo');
    var removeRow = document.getElementById('photo-rm'), note = document.getElementById('photo-note');
    var avatar = document.getElementById('photo'), saved = form.getAttribute('data-saved-photo');
    var MAX = 2 * 1024 * 1024, preview = '';

    function counter() { count.textContent = bio.value.length; count.parentNode.classList.toggle('over', bio.value.length > 400); }
    function picture(url) {
        var img = avatar.querySelector('img');
        if (img) img.remove();
        if (!url) return;
        img = document.createElement('img');
        img.alt = '';
        img.onerror = function () { img.remove(); };
        img.src = url;
        avatar.appendChild(img);
    }
    function say(text, bad) { note.textContent = text; note.hidden = !text; note.classList.toggle('is-bad', !!bad); }
    function free() { if (preview) URL.revokeObjectURL(preview); preview = ''; }

    bio.addEventListener('input', counter);
    counter();

    file.addEventListener('change', function () {
        var f = file.files[0];
        free();
        if (!f) { picture(remove.checked ? '' : saved); say(''); return; }
        var problem = !/^image\/(png|jpeg)$/.test(f.type) ? 'Choose a JPG or PNG image.' : f.size > MAX ? 'The photo is larger than 2 MB.' : '';
        if (problem) { file.value = ''; picture(remove.checked ? '' : saved); say(problem, true); return; }
        remove.checked = false;
        preview = URL.createObjectURL(f);
        picture(preview);
        say('This is a preview. Press Save changes to keep the photo.');
    });
    remove.addEventListener('change', function () {
        if (remove.checked) { file.value = ''; free(); }
        picture(remove.checked ? '' : saved);
        say(remove.checked ? 'Press Save changes to remove your photo. Your initials are shown instead.' : '');
    });
    form.addEventListener('reset', function () {
        setTimeout(function () { free(); picture(saved); say(''); counter(); removeRow.hidden = !saved; }, 0);
    });

    sendOnce(form, 'Saving…');
})();

/* After a refused form: go to the first field to correct, on whichever tab is open */
(function () {
    var wrong = document.querySelector('[role="tabpanel"]:not([hidden]) [aria-invalid="true"], [role="tabpanel"]:not([hidden]) .err');
    if (wrong) { wrong.focus(); wrong.scrollIntoView({ block: 'center' }); }
})();
