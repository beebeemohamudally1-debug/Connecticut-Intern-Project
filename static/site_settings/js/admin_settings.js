/* Admin Settings page (templates/site_settings/admin_settings.html)
   1. Tabs: Company / Logo and documents / Payments. The open tab is remembered in the form,
      so after Save the same tab opens again.
   2. Logo: shows the chosen picture straight away (before saving) and checks its type and size.
   3. PDF preview: the name, contact details, BRN and VAT update as you type. */
(function () {
  var form = document.querySelector('[data-settings]');
  if (!form) return;

  /* ---------- 1. Tabs ---------- */
  var tabs = Array.prototype.slice.call(form.querySelectorAll('[role="tab"]'));
  var tabInput = form.querySelector('[data-tab-input]');

  function openTab(tab, focus) {
    tabs.forEach(function (t) {
      var on = t === tab;
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      t.tabIndex = on ? 0 : -1;
      document.getElementById(t.getAttribute('aria-controls')).hidden = !on;
    });
    tabInput.value = tab.getAttribute('data-tab');
    if (focus) tab.focus();
    var url = new URL(location.href);
    url.searchParams.set('tab', tabInput.value);
    history.replaceState(history.state, '', url);
  }

  tabs.forEach(function (tab, i) {
    tab.addEventListener('click', function () { openTab(tab, false); });
    tab.addEventListener('keydown', function (e) {
      var next = null;
      if (e.key === 'ArrowRight') next = tabs[(i + 1) % tabs.length];
      if (e.key === 'ArrowLeft') next = tabs[(i - 1 + tabs.length) % tabs.length];
      if (e.key === 'Home') next = tabs[0];
      if (e.key === 'End') next = tabs[tabs.length - 1];
      if (next) { e.preventDefault(); openTab(next, true); }
    });
  });

  /* ---------- 2. Logo ---------- */
  var logoInput = form.querySelector('[data-logo-input]');
  var logoImgs = form.querySelectorAll('[data-logo-img]');
  var logoName = form.querySelector('[data-logo-name]');
  var removeBox = form.querySelector('[data-logo-remove]');
  var savedSrc = logoImgs.length ? logoImgs[0].getAttribute('src') : '';
  var defaultSrc = logoImgs.length ? logoImgs[0].getAttribute('data-default') : '';
  var objectUrl = '';
  var tempNote = form.querySelector('[data-temp-note]');

  function showLogo(src) {
    Array.prototype.forEach.call(logoImgs, function (img) { img.src = src; });
  }

  if (logoInput) {
    logoInput.addEventListener('change', function () {
      var file = logoInput.files && logoInput.files[0];
      if (objectUrl) { URL.revokeObjectURL(objectUrl); objectUrl = ''; }
      logoName.textContent = '';
      logoName.classList.remove('is-error');
      if (tempNote) tempNote.hidden = false;
      if (!file) { showLogo(savedSrc); return; }
      if (['image/png', 'image/jpeg'].indexOf(file.type) === -1) {
        logoName.textContent = 'Choose a PNG or JPG picture.';
        logoName.classList.add('is-error');
        logoInput.value = '';
        showLogo(savedSrc);
        return;
      }
      if (file.size > 2 * 1024 * 1024) {
        logoName.textContent = 'This picture is over 2 MB. Choose a smaller one.';
        logoName.classList.add('is-error');
        logoInput.value = '';
        showLogo(savedSrc);
        return;
      }
      objectUrl = URL.createObjectURL(file);
      if (tempNote) tempNote.hidden = true;
      showLogo(objectUrl);
      logoName.textContent = file.name + ' (saved when you click Save settings)';
      if (removeBox) removeBox.checked = false;
    });
  }

  if (removeBox) {
    if (removeBox.checked) showLogo(defaultSrc);     // still ticked after a save that failed
    removeBox.addEventListener('change', function () {
      if (removeBox.checked && logoInput) { logoInput.value = ''; logoName.textContent = ''; }
      showLogo(removeBox.checked ? defaultSrc : savedSrc);
    });
  }

  /* ---------- 3. PDF preview ---------- */
  function updatePreview(key, value) {
    value = value.trim();
    form.querySelectorAll('[data-show="' + key + '"]').forEach(function (el) {
      el.textContent = value || el.getAttribute('data-fallback') || '';
    });
    form.querySelectorAll('[data-show-sep="' + key + '"]').forEach(function (el) {
      el.hidden = !value;
    });
  }

  form.querySelectorAll('[data-preview]').forEach(function (input) {
    var key = input.getAttribute('data-preview');
    input.addEventListener('input', function () { updatePreview(key, input.value); });
    if (key !== 'name' && key !== 'brn' && key !== 'vat') updatePreview(key, input.value);
  });
})();
