/* Row actions on the admin lists (section 6.12, Action buttons).
   Every row button with data-ra opens the one warning pop-up (templates/accounts/_row_actions.html) with
   its own title, text and confirm button. Confirm posts a normal form to data-ra-url, with next = this list,
   so the page comes back here with the saved or refused message. Nothing is changed without Confirm.
   - data-ra-blocked: the action cannot be done now; the pop-up only explains why (and links where to go).
   - data-ra-reason="required": the reason box must be filled in before Confirm.
   Clicks are caught on the document, so rows swapped in by admin_swap.js work too. */
(function () {
  if (window.hcRowActions) return;              // loaded again after a page swap
  window.hcRowActions = true;

  function dialog() { return document.getElementById('ra-dialog'); }
  function part(box, name) { return box.querySelector('[data-ra-' + name + ']'); }

  function open(btn) {
    var box = dialog();
    if (!box || typeof box.showModal !== 'function') return false;
    var d = btn.dataset, blocked = d.raBlocked || '';
    var tone = blocked ? 'off' : (d.raTone || 'warn');
    box.className = 'ra-modal is-' + tone;
    part(box, 'icon').textContent = tone === 'ok' ? '\u2713' : (blocked ? 'i' : '!');
    part(box, 'title').textContent = d.raTitle || 'Are you sure?';
    part(box, 'text').textContent = blocked || d.raText || '';

    var list = part(box, 'list');
    list.innerHTML = '';
    (d.raNotes || '').split('||').forEach(function (line) {
      line = line.trim();
      if (!line) return;
      var li = document.createElement('li');
      li.textContent = line;
      list.appendChild(li);
    });
    list.hidden = !list.children.length;

    var form = part(box, 'form');
    form.action = d.raUrl || '';
    part(box, 'next').value = location.pathname + location.search;
    var extra = part(box, 'extra');
    extra.innerHTML = '';
    new URLSearchParams(d.raFields || '').forEach(function (value, name) {
      var input = document.createElement('input');
      input.type = 'hidden'; input.name = name; input.value = value;
      extra.appendChild(input);
    });

    var reasonBox = part(box, 'reason-box'), reason = part(box, 'reason-input');
    var wantReason = !blocked && (d.raReason === 'required' || d.raReason === 'optional');
    reasonBox.hidden = !wantReason;
    reasonBox.classList.remove('has-error');
    part(box, 'reason-error').hidden = true;
    reason.value = '';
    reason.name = wantReason ? (d.raReasonName || 'reason') : '';
    reason.required = wantReason && d.raReason === 'required';
    reason.maxLength = parseInt(d.raReasonMax || '500', 10);
    part(box, 'reason-label').textContent = (d.raReasonLabel || 'Reason') + (reason.required ? '' : ' (optional)');

    var link = part(box, 'link');
    link.hidden = !d.raLink;
    link.href = d.raLink || '#';
    link.textContent = d.raLinkLabel || 'Open';

    var confirm = part(box, 'confirm');
    confirm.hidden = !!blocked;
    confirm.disabled = false;
    confirm.textContent = d.raConfirm || 'Confirm';
    part(box, 'cancel').textContent = blocked ? 'Close' : (d.raCancelLabel || 'Cancel');

    box.showModal();
    (wantReason ? reason : (blocked ? part(box, 'cancel') : confirm)).focus();
    return true;
  }

  document.addEventListener('click', function (event) {
    var btn = event.target.closest('[data-ra]');
    if (btn) {
      event.preventDefault();
      event.stopPropagation();                  // e.g. a notification row would mark itself as read
      open(btn);
      return;
    }
    var box = dialog();
    if (!box || !box.open) return;
    if (event.target.closest('[data-ra-cancel]') || event.target === box) box.close();
  }, true);

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches || !form.matches('[data-ra-form]')) return;
    var box = dialog(), reason = part(box, 'reason-input');
    if (reason.required && !reason.value.trim()) {
      event.preventDefault();
      part(box, 'reason-box').classList.add('has-error');
      part(box, 'reason-error').hidden = false;
      reason.focus();
      return;
    }
    var confirm = part(box, 'confirm');
    if (confirm.disabled) { event.preventDefault(); return; }      // no second click while it is saving
    confirm.disabled = true;
    confirm.textContent = 'Saving...';
  }, true);
})();
