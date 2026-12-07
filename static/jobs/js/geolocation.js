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
                showStatus(
                    "Location capture requires HTTPS or localhost.",
                    true
                );
                return;
            }

            if (!navigator.geolocation) {
                showStatus(
                    "Your browser does not support location capture.",
                    true
                );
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

                    showStatus(message, true);
                    setBusy(false);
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