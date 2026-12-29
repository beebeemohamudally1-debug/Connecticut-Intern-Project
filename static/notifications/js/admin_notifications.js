/*
  Administrator Notifications.
  - The filter buttons (All, Unread, Read, one kind) and the pages are links: the server filters and
    cuts the list into pages (accounts/paging.py), and sends the count of each button.
  - "Mark all as read" and clicking an item mark it as read, and the counts and summary are updated.
  - Reading is also saved on the server: POST to the item's data-read-url, and
    to the box's data-read-all-url for "Mark all as read" (notifications app).
*/
(function () {
  var box = document.querySelector('[data-notifications]');
  if (!box) return;

  var items = Array.prototype.slice.call(box.querySelectorAll('[data-item]'));
  var markAll = document.querySelector('[data-mark-all]');
  var title = document.querySelector('[data-title]');
  var summary = document.querySelector('[data-summary]');
  var csrf = box.dataset.csrf || '';

  function isUnread(item) { return item.dataset.read === '0'; }

  function badge(key) { return document.querySelector('.nt-filter [data-count="' + key + '"]'); }

  // read: how many notifications were just marked as read (counts come from the server)
  function updateCounts(read) {
    var unreadBadge = badge('unread'), readBadge = badge('read');
    var unread = unreadBadge ? Math.max(0, parseInt(unreadBadge.textContent, 10) - read) : 0;
    if (unreadBadge) unreadBadge.textContent = unread;
    if (readBadge) readBadge.textContent = parseInt(readBadge.textContent, 10) + read;
    if (summary) summary.textContent = unread + ' unread notification' + (unread === 1 ? '' : 's') + ' · Important updates, all in one place.';
    if (title) title.textContent = unread ? 'You’re up to date. Almost.' : 'You’re all caught up.';
    if (markAll) markAll.disabled = unread === 0;
  }

  // Save the read state and confirm server success.
  async function save(url) {
    if (!url) {
      throw new Error('Missing notification URL');
    }

    var response = await fetch(url, {
      method: 'POST',
      headers: {
        'X-CSRFToken': csrf
      },
      credentials: 'same-origin'
    });

    if (!response.ok || response.redirected) {
      throw new Error('Could not save read state (' + response.status + ')');
    }

    var data = await response.json();

    if (data.success !== true) {
      throw new Error('Notification update failed');
    }

    return data;
  }

  // Notify other notification components of a successful update.
  function notifyUpdated(notificationId = null, all = false) {
    document.dispatchEvent(new CustomEvent('notifications:updated', {
      detail: {
        notificationId: notificationId,
        all: all,
        source: 'admin-page'
      }
    }));
  }

  function setRead(item) {
    item.dataset.read = '1';
    item.classList.remove('unread');
    var one = item.querySelector('[data-mark-one]');
    if (one) one.remove();
    var state = item.querySelector('[data-state]');
    if (state) state.textContent = 'Read';
  }

  // "Mark as read" button of one row (section 6.12): the same save as clicking the row, without opening it
  items.forEach(function (item) {
    var button = item.querySelector('[data-mark-one]');
    if (!button) return;
    button.addEventListener('click', async function (event) {
      event.stopPropagation();
      if (!isUnread(item) || item.dataset.saving === '1') return;
      item.dataset.saving = '1';
      button.disabled = true;
      try {
        await save(item.dataset.readUrl);
        setRead(item);
        updateCounts(1);
        notifyUpdated(item.dataset.notificationId);
      } catch (error) {
        console.error(error);
        alert('Could not mark notification as read. Please try again.');
        button.disabled = false;
      } finally {
        delete item.dataset.saving;
      }
    });
  });

  items.forEach(function (item) {
    item.addEventListener('click', async function (event) {
      if (!isUnread(item)) return;

      var link = event.target.closest('a[href]');

      if (link) {
        event.preventDefault();
      }

      if (item.dataset.saving === '1') return;

      item.dataset.saving = '1';

      try {
        await save(item.dataset.readUrl);

        setRead(item);
        updateCounts(1);
        notifyUpdated(item.dataset.notificationId);

        if (link) {
          window.location.href = link.href;
        }

      } catch (error) {
        console.error(error);
        alert('Could not mark notification as read. Please try again.');
      } finally {
        delete item.dataset.saving;
      }
    });
  });

  if (markAll) {
    markAll.addEventListener('click', async function () {
      if (markAll.disabled) return;

      markAll.disabled = true;

      try {
        await save(box.dataset.readAllUrl);

        items.forEach(setRead);
        var unreadBadge = badge('unread');
        updateCounts(unreadBadge ? parseInt(unreadBadge.textContent, 10) : 0);   // every notification, not only this page
        notifyUpdated(null, true);

      } catch (error) {
        console.error(error);
        alert('Could not mark all notifications as read. Please try again.');
        updateCounts(0);
      }
    });
  }

  // Synchronise changes originating from the notification dropdown.
  document.addEventListener('notifications:updated', function (event) {
    if (!box.isConnected) return;               // an older copy of the list, replaced by admin_swap.js
    if (!event.detail || event.detail.source !== 'dropdown') return;

    var read = 0;
    items.forEach(function (item) {
      if (
        isUnread(item) && (event.detail.all ||
        item.dataset.notificationId === String(event.detail.notificationId))
      ) {
        setRead(item);
        read += 1;
      }
    });
    if (event.detail.all) {
      var unreadBadge = badge('unread');
      read = unreadBadge ? parseInt(unreadBadge.textContent, 10) : read;
    }

    updateCounts(read);
  });

  updateCounts(0);
  })();