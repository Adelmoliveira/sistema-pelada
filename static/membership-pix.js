(() => {
    "use strict";

    const page = document.querySelector("#membership-page");
    if (!page) return;

    const enabled = page.dataset.pixEnabled === "true";
    const fee = Number(page.dataset.monthlyFee);
    const csrf = document.querySelector(
        'meta[name="csrf-token"]'
    )?.content || "";

    const months = Array.from(
        page.querySelectorAll(".membership-month:not(:disabled)")
    );

    const selectAll = document.querySelector("#membership-select-all");
    const count = document.querySelector("#membership-count");
    const total = document.querySelector("#membership-total");
    const pay = document.querySelector("#membership-pay");

    const modalElement = document.querySelector("#membership-pix-modal");
    const modal = bootstrap.Modal.getOrCreateInstance(modalElement);

    const box = document.querySelector("#membership-pix-status");
    const amount = document.querySelector("#membership-pix-amount");
    const details = document.querySelector("#membership-pix-details");
    const image = document.querySelector("#membership-pix-image");
    const payload = document.querySelector("#membership-pix-payload");
    const copy = document.querySelector("#membership-pix-copy");
    const expiration = document.querySelector("#membership-pix-expiration");

    let timer;
    let generation = 0;
    let busy = false;
    let refreshOnClose = false;

    const currency = new Intl.NumberFormat("pt-BR", {
        style: "currency",
        currency: "BRL"
    });

    function selectedMonths() {
        return months.filter(month => month.checked);
    }

    function update() {
        const selected = selectedMonths();

        if (count) {
            count.textContent =
                `${selected.length} mensalidade(s) selecionada(s)`;
        }

        if (total) {
            total.textContent =
                currency.format(selected.length * fee / 100);
        }

        if (pay) {
            pay.disabled =
                !enabled || busy || selected.length === 0;
        }

        if (selectAll) {
            selectAll.disabled =
                !enabled || busy || months.length === 0;

            selectAll.textContent =
                months.length && selected.length === months.length
                    ? "Desmarcar todos"
                    : "Selecionar todos os meses restantes";
        }
    }

    function message(text, type = "info") {
        box.className = `alert alert-${type}`;
        box.textContent = text;
    }

    function clearPix() {
        details.hidden = true;
        payload.value = "";
        image.removeAttribute("src");
        expiration.textContent = "";
    }

    function stopPolling() {
        clearTimeout(timer);
        generation++;
    }

    async function fetchJson(url, options = {}) {
        const response = await fetch(url, {
            credentials: "same-origin",
            cache: "no-store",
            ...options
        });

        const data = await response.json();

        if (!response.ok) {
            throw new Error(
                data.error || "Solicitacao indisponivel."
            );
        }

        return data;
    }

    function displayCharge(data) {
        amount.textContent = currency.format(
            Number(data.amount_cents) / 100
        );

        if (data.status === "settled" && data.paid === true) {
            clearPix();
            message(
                "Pagamento confirmado! Mensalidades atualizadas.",
                "success"
            );
            refreshOnClose = true;
            stopPolling();
            return false;
        }

        if (data.status === "requires_review") {
            clearPix();
            message(
                "Pagamento em revisao financeira. Nao pague novamente.",
                "warning"
            );
            refreshOnClose = true;
            return false;
        }

        if (["expired", "cancelled", "failed"].includes(data.status)) {
            clearPix();
            message(
                "Cobranca encerrada. Atualize suas mensalidades.",
                "warning"
            );
            refreshOnClose = true;
            return false;
        }

        if (data.awaiting_reconciliation) {
            clearPix();
            message(
                "Pix vencido. Aguardando conciliacao financeira.",
                "warning"
            );
            return true;
        }

        if (data.status === "pending" && data.payload && data.image) {
            image.src = data.image;
            payload.value = data.payload;
            details.hidden = false;

            expiration.textContent = data.expires_at
                ? "Validade: " + new Date(
                    data.expires_at
                ).toLocaleString("pt-BR")
                : "";

            message("Aguardando pagamento...");
        } else {
            clearPix();
            message("Aguardando confirmacao da cobranca...");
        }

        return true;
    }

    function poll(url, token, attempt = 0) {
        if (token !== generation) return;

        if (attempt >= 120) {
            clearPix();
            message(
                "Consulta pausada. Reabra a cobranca para acompanhar.",
                "warning"
            );
            refreshOnClose = true;
            return;
        }

        clearTimeout(timer);

        timer = setTimeout(async () => {
            if (token !== generation) return;

            try {
                const data = await fetchJson(url);

                if (token !== generation) return;

                if (displayCharge(data)) {
                    poll(url, token, attempt + 1);
                }
            } catch (error) {
                if (token !== generation) return;

                clearPix();
                message(
                    "Aguardando conexao para consultar o pagamento.",
                    "warning"
                );

                poll(url, token, attempt + 1);
            }
        }, 5000);
    }

    months.forEach(month => {
        month.addEventListener("change", update);
    });

    selectAll?.addEventListener("click", () => {
        const checked = selectedMonths().length !== months.length;

        months.forEach(month => {
            month.checked = checked;
        });

        update();
    });

    pay?.addEventListener("click", async () => {
        if (!enabled || busy || !csrf) return;

        const selected = selectedMonths().map(month => month.value);

        if (!selected.length) return;

        busy = true;
        refreshOnClose = true;
        update();
        stopPolling();

        const token = generation;

        clearPix();
        amount.textContent = currency.format(selected.length * fee / 100);
        message("Gerando cobranca Pix...");
        modal.show();

        try {
            const data = await fetchJson(page.dataset.purchaseUrl, {
                method: "POST",
                headers: {
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "X-CSRFToken": csrf
                },
                body: JSON.stringify({months: selected})
            });

            if (token !== generation) return;

            if (displayCharge(data)) {
                poll(data.status_url, token);
            }

        } catch (error) {
            if (token !== generation) return;

            clearPix();
            message(error.message, "danger");
        } finally {
            busy = false;
            update();
        }
    });

    page.querySelectorAll(".membership-resume").forEach(button => {
        button.addEventListener("click", async () => {
            if (busy) return;

            busy = true;
            refreshOnClose = true;
            update();
            stopPolling();

            const token = generation;
            clearPix();
            amount.textContent = "";
            message("Consultando cobranca Pix...");
            modal.show();

            try {
                const data = await fetchJson(button.dataset.statusUrl);

                if (token !== generation) return;

                if (displayCharge(data)) {
                    poll(data.status_url, token);
                }
            } catch (error) {
                if (token !== generation) return;
                clearPix();
                message(error.message, "danger");
            } finally {
                busy = false;
                update();
            }
        });
    });

    copy.addEventListener("click", async () => {
        if (!payload.value || details.hidden) return;

        try {
            await navigator.clipboard.writeText(payload.value);
            copy.textContent = "Pix copiado!";
        } catch (error) {
            payload.focus();
            payload.select();
            copy.textContent = "Selecione e copie o codigo";
        }
    });

    modalElement.addEventListener("hidden.bs.modal", () => {
        stopPolling();
        clearPix();
        copy.textContent = "Copiar Pix";

        if (refreshOnClose) {
            window.location.reload();
        }
    });

    update();
})();
