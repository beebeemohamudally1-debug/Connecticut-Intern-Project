document.addEventListener("DOMContentLoaded", function () {
    const forms = document.querySelectorAll(
        "form[data-capture-location]"
    );

    forms.forEach(function (form) {
        let pending = false;

        const status = form.querySelector(
            "[data-location-status]"
        );

        function showStatus(message, isError = false) {
            if (status) {
                status.textContent = message;
                status.style.color = isError
                    ? "#b91c1c"
                    : "#475569";
            }
        }

        function setBusy(busy) {
            pending = busy;

            form.querySelectorAll(
                'button[type="submit"], button:not([type]), input[type="submit"]'
            ).forEach(function (button) {
                button.disabled = busy;
            });
        }

        // Report a capture failure separately: never submit the clock or visit
        // action without valid coordinates, and never upload the photo on failure.
        function reportFailure(reason, message) {
            showStatus(message, true);
            const url = form.dataset.locationIssueUrl;
            const csrf = form.querySelector('input[name="csrfmiddlewaretoken"]');
            if (!url || !csrf) {
                setBusy(false);
                return;
            }
            const data = new URLSearchParams({
                csrfmiddlewaretoken: csrf.value,
                action: form.dataset.locationAction || "",
                reason: reason
            });
            fetch(url, {method: "POST", credentials: "same-origin", body: data})
                .then(function (response) {
                    if (!response.ok) throw new Error("Location warning not saved");
                    return response.json();
                })
                .then(function (result) {
                    if (!result.recorded) throw new Error("Location warning not saved");
                    showStatus(message + " The administrator has been alerted.", true);
                })
                .catch(function () {
                    showStatus(message + " The warning could not be saved. Please contact the administrator if the problem continues.", true);
                })
                .finally(function () { setBusy(false); });
        }

        function setField(name, value) {
            let field = form.querySelector(
                'input[name="' + name + '"]'
            );

            if (!field) {
                field = document.createElement("input");
                field.type = "hidden";
                field.name = name;
                form.appendChild(field);
            }

            field.value = value;
        }

        form.addEventListener("submit", function (event) {
            event.preventDefault();

            if (pending) {
                return;
            }

            const submitter = event.submitter;

            if (!window.isSecureContext) {
                setBusy(true);
                reportFailure("insecure", "Location capture requires HTTPS or localhost.");
                return;
            }

            if (!navigator.geolocation) {
                setBusy(true);
                reportFailure("unsupported", "Your browser does not support location capture.");
                return;
            }

            setBusy(true);

            showStatus(
                "Obtaining your current location. Please wait..."
            );

            navigator.geolocation.getCurrentPosition(
                function (position) {
                    setField(
                        "latitude",
                        position.coords.latitude.toFixed(6)
                    );

                    setField(
                        "longitude",
                        position.coords.longitude.toFixed(6)
                    );

                    setField(
                        "accuracy",
                        position.coords.accuracy
                    );

                    showStatus(
                        "Location captured. Saving your record..."
                    );

                    if (
                        submitter &&
                        submitter.hasAttribute("formaction")
                    ) {
                        form.action = submitter.formAction;
                    }

                    HTMLFormElement.prototype.submit.call(form);
                },

                function (error) {
                    let message;

                    switch (error.code) {
                        case 1:
                            message =
                                "Location permission denied. " +
                                "Enable location access and try again.";
                            break;

                        case 2:
                            message =
                                "Your location is unavailable. " +
                                "Check your device location settings.";
                            break;

                        case 3:
                            message =
                                "Location request timed out. " +
                                "Please try again.";
                            break;

                        default:
                            message =
                                "Unable to capture your location. " +
                                "Please try again.";
                    }

                    const reason = {1: "denied", 2: "unavailable", 3: "timeout"}[error.code] || "unknown";
                    reportFailure(reason, message);
                },

                {
                    enableHighAccuracy: true,
                    timeout: 20000,
                    maximumAge: 0
                }
            );
        });
    });
});