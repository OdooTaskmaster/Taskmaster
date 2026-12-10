(() => {
    "use strict";
    const recipient = document.getElementById("risk-recipient");
    if (recipient) {
        const form = recipient.form;
        const status = document.getElementById("risk-recipient-status");
        form.addEventListener("submit", (event) => event.preventDefault());
        form.querySelector("button[type=submit]").hidden = true;
        recipient.options[0].disabled = true;
        recipient.addEventListener("change", async () => {
            if (!recipient.value || recipient.disabled) return;
            const data = new FormData(form);
            data.set("autosave", "1");
            recipient.disabled = true;
            status.textContent = "Сохраняем выбор…";
            try {
                const response = await fetch(form.action, { method: "POST", body: data, redirect: "error" });
                if (response.status === 204) {
                    status.textContent = "Получатель выбран для этой карточки в текущем сеансе.";
                } else if (response.status === 409) {
                    recipient.value = "";
                    status.textContent = "Получатель недоступен или его доступ изменился. Обновите карточку.";
                } else {
                    throw new Error("Recipient selection was not confirmed");
                }
            } catch {
                // Reset the control so the same option can be chosen again after an ambiguous failure.
                recipient.value = "";
                status.textContent = "Не удалось подтвердить сохранение. Выберите исполнителя снова.";
            } finally {
                recipient.disabled = false;
            }
        });
    }
    const form = document.getElementById("risk-analyze");
    if (!form) return;
    let pending = false;
    form.addEventListener("submit", (event) => {
        if (pending) {
            event.preventDefault();
            return;
        }
        pending = true;
        const button = form.querySelector("button[type=submit]");
        button.disabled = true;
        button.textContent = "Агент работает…";
        form.setAttribute("aria-busy", "true");
        document.getElementById("risk-analysis-state").hidden = false;
        // Keep the question intact: the browser still needs to serialize it for POST.
    });
    window.addEventListener("pageshow", () => {
        pending = false;
        const button = form.querySelector("button[type=submit]");
        button.disabled = false;
        button.textContent = "Разобрать риск";
        form.removeAttribute("aria-busy");
        document.getElementById("risk-analysis-state").hidden = true;
    });
})();
