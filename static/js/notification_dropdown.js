
document.addEventListener('DOMContentLoaded', function () {
    const dropdown = document.querySelector('[data-notification-dropdown]');
    if (!dropdown) return;

    const toggle = dropdown.querySelector('[data-notification-toggle]');
    const popup = dropdown.querySelector('[data-notification-popup]');
    const list = dropdown.querySelector('[data-notification-list]');
    const badge = dropdown.querySelector('[data-notification-count]');
    const readAllButton = dropdown.querySelector('[data-notification-read-all]');

    const listUrl = dropdown.dataset.listUrl;
    const countUrl = dropdown.dataset.countUrl;
    const readAllUrl = dropdown.dataset.readAllUrl;
    const readUrlTemplate = dropdown.dataset.readUrlTemplate;

    function notifyUpdated(notificationId = null, all = false) {
        document.dispatchEvent(
            new CustomEvent('notifications:updated', {
                detail: {
                    notificationId: notificationId,
                    all: all,
                    source: 'dropdown'
                }
            })
        );
    }

    function getCSRFToken() {
        const cookie = document.cookie
            .split('; ')
            .find(row => row.startsWith('csrftoken='));

        return cookie
            ? decodeURIComponent(cookie.split('=').slice(1).join('='))
            : '';
    }

    async function getJSON(url, options = {}) {
        const response = await fetch(url, {
            credentials: 'same-origin',
            ...options
        });

        if (!response.ok) {
            throw new Error(`Request failed: ${response.status}`);
        }

        return response.json();
    }

    async function updateCount() {
        const data = await getJSON(countUrl);
        const count = data.unread_count;

        badge.textContent = count;
        badge.hidden = count === 0;

        toggle.setAttribute(
            'aria-label',
            `Notifications, ${count} unread`
        );

        // Synchronise the Customer sidebar counter.
        document.querySelectorAll(
            '[data-customer-unread-count]'
        ).forEach(function (counter) {
            counter.textContent = count;
            counter.hidden = count === 0;
        });

        // Synchronise the Customer notification page.
        const title = document.querySelector(
            '[data-customer-notification-title]'
        );

        const summary = document.querySelector(
            '[data-customer-notification-summary]'
        );

        const form = document.querySelector(
            '[data-customer-notification-form]'
        );

        if (title) {
            title.textContent = count
                ? 'You’re up to date. Almost.'
                : 'You’re all caught up.';
        }

        if (summary) {
            summary.textContent =
                `${count} unread notification${count === 1 ? '' : 's'} · Important updates, all in one place.`;
        }

        if (form) {
            const button = form.querySelector(
                'button[type="submit"]'
            );

            if (button) {
                button.disabled =
                    count === 0 || form.dataset.saving === '1';
            }
        }
    }

    function createNotificationItem(notification) {
        const button = document.createElement('button');

        button.type = 'button';
        button.className = 'notification-popup-item';

        if (!notification.is_read) {
            button.classList.add('unread');
        }

        const title = document.createElement('strong');
        title.textContent = notification.title;

        const message = document.createElement('span');
        message.textContent = notification.message;

        const date = document.createElement('span');

        date.textContent = new Date(
            notification.created_at
        ).toLocaleString('en-MU', {
            dateStyle: 'medium',
            timeStyle: 'short'
        });

        button.append(title, message, date);


button.addEventListener('click', async function () {
    button.disabled = true;

    try {
        if (!notification.is_read) {
            const url = readUrlTemplate.replace(
                /\/0\/read\/$/,
                `/${notification.id}/read/`
            );

            await getJSON(url, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': getCSRFToken()
                }
            });

            notification.is_read = true;
            button.classList.remove('unread');
            notifyUpdated(notification.id);
            await updateCount();
        }

        // Open the relevant page, even if already read.
        if (notification.url) {
            const destination = new URL(
                notification.url,
                window.location.origin
            );

            if (destination.origin === window.location.origin) {
                window.location.assign(destination.href);
            }
        }

    } catch (error) {
        console.error(error);
        alert('Could not open this notification.');
    } finally {
        button.disabled = false;
    }
});




return button;

}
    async function loadNotifications() {
        list.replaceChildren();

        const loading = document.createElement('p');
        loading.textContent = 'Loading notifications...';
        list.appendChild(loading);

        try {
            const data = await getJSON(listUrl);

            const notifications = data.notifications
                .slice()
                .sort((a, b) =>
                    new Date(b.created_at) - new Date(a.created_at)
                )
                .slice(0, 5);

            list.replaceChildren();

            if (notifications.length === 0) {
                const empty = document.createElement('p');
                empty.textContent = 'No notifications yet.';
                list.appendChild(empty);
                return;
            }

            notifications.forEach(notification => {
                list.appendChild(
                    createNotificationItem(notification)
                );
            });

        } catch (error) {
            console.error(error);
            list.replaceChildren();

            const message = document.createElement('p');
            message.textContent = 'Unable to load notifications.';
            list.appendChild(message);
        }
    }

    toggle.addEventListener('click', async function () {
        const opening = popup.hidden;

        popup.hidden = !opening;
        toggle.setAttribute('aria-expanded', String(opening));

        if (opening) {
            await Promise.allSettled([
                loadNotifications(),
                updateCount()
            ]);
        }
    });

    readAllButton.addEventListener('click', async function () {
        readAllButton.disabled = true;

        try {
            await getJSON(readAllUrl, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': getCSRFToken()
                }
            });

            notifyUpdated(null, true);
            await Promise.all([
                loadNotifications(),
                updateCount()
            ]);

        } catch (error) {
            console.error(error);
            alert('Could not mark all notifications as read.');
        } finally {
            readAllButton.disabled = false;
        }
    });

    document.addEventListener('click', function (event) {
        if (!dropdown.contains(event.target)) {
            popup.hidden = true;
            toggle.setAttribute('aria-expanded', 'false');
        }
    });

    // Update the Customer notification page after a successful read.
    function updateCustomerReadState(notificationId = null, all = false) {
        const scope = document.getElementById('cp-notif-list');

        if (!scope) return;

        scope.querySelectorAll('[data-notification-id]').forEach(function (row) {
            if (all || row.dataset.notificationId === String(notificationId)) {
                row.classList.remove('is-unread');

                const state = row.querySelector('[data-notification-state]');

                if (state) {
                    state.textContent = 'Read';
                }

                const dot = row.querySelector('.cp-dot');

                if (dot) {
                    dot.remove();
                }

                const filters = (row.dataset.cpTab || '')
                    .split(/\s+/)
                    .filter(value => value && value !== 'unread');

                row.dataset.cpTab = filters.join(' ');
            }
        });

        // Reapply the currently selected Customer filter.
        const activeTab = document.querySelector(
            '[data-cp-tabs="cp-notif-list"] [aria-selected="true"]'
        );

        if (activeTab) {
            activeTab.click();
        }
    }

    // Receive successful updates from the notification dropdown.
    document.addEventListener('notifications:updated', function (event) {
        if (!event.detail || event.detail.source !== 'dropdown') return;

        updateCustomerReadState(
            event.detail.notificationId,
            event.detail.all
        );
    });

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && !popup.hidden) {
            popup.hidden = true;
            toggle.setAttribute('aria-expanded', 'false');
            toggle.focus();
        }
    });

    document.addEventListener('notifications:updated', function (event) {
        if (!event.detail || event.detail.source === 'dropdown') {
            return;
        }

        updateCount().catch(console.error);

        if (!popup.hidden) {
            loadNotifications().catch(console.error);
        }
    });

    // Handle Mark all as read from the Customer notification page.
    const customerForm = document.querySelector(
        '[data-customer-notification-form]'
    );

    if (customerForm) {
        customerForm.addEventListener('submit', async function (event) {
            event.preventDefault();

            const button = customerForm.querySelector(
                'button[type="submit"]'
            );

            if (customerForm.dataset.saving === '1') return;

            customerForm.dataset.saving = '1';
            button.disabled = true;

            try {
                const data = await getJSON(
                    customerForm.dataset.readAllUrl,
                    {
                        method: 'POST',
                        headers: {
                            'X-CSRFToken': getCSRFToken()
                        }
                    }
                );

                if (data.success !== true) {
                    throw new Error('Notification update failed');
                }

                updateCustomerReadState(null, true);

                delete customerForm.dataset.saving;

                document.dispatchEvent(
                    new CustomEvent('notifications:updated', {
                        detail: {
                            notificationId: null,
                            all: true,
                            source: 'customer-page'
                        }
                    })
                );

            } catch (error) {
                console.error(error);
                alert('Could not mark all notifications as read. Please try again.');

                delete customerForm.dataset.saving;
                button.disabled = false;
            }
        });
    }
    // Handle individual Customer notification clicks.
    const customerList = document.getElementById('cp-notif-list');

    if (customerList) {
        customerList.querySelectorAll('[data-notification-id]')
            .forEach(function (row) {
                row.addEventListener('click', async function (event) {
                    event.preventDefault();

                    if (row.dataset.saving === '1') return;

                    row.dataset.saving = '1';

                    try {
                        if (row.classList.contains('is-unread')) {
                            const data = await getJSON(
                                row.dataset.readUrl,
                                {
                                    method: 'POST',
                                    headers: {
                                        'X-CSRFToken': getCSRFToken()
                                    }
                                }
                            );

                            if (data.success !== true) {
                                throw new Error('Notification update failed');
                            }

                            updateCustomerReadState(
                                row.dataset.notificationId
                            );

                            document.dispatchEvent(
                                new CustomEvent('notifications:updated', {
                                    detail: {
                                        notificationId: row.dataset.notificationId,
                                        all: false,
                                        source: 'customer-page'
                                    }
                                })
                            );
                        }

                        // Navigate only to a valid same-origin destination.
                        if (row.dataset.destinationUrl) {
                            const destination = new URL(
                                row.dataset.destinationUrl,
                                window.location.origin
                            );

                            if (destination.origin === window.location.origin) {
                                window.location.assign(destination.href);
                            }
                        }

                    } catch (error) {
                        console.error(error);
                        alert('Could not open this notification. Please try again.');
                    } finally {
                        delete row.dataset.saving;
                    }
                });
            });
    }

    updateCount().catch(console.error);
});
