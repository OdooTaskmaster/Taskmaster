"use strict";
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const script = readFileSync(join(__dirname, "../static/src/js/risk_detail.js"), "utf8");

test("native POST preserves question, announces progress and blocks repeat submit", () => {
    const button = { disabled: false };
    const notice = { hidden: true };
    const attrs = {};
    let submit, pageshow;
    const form = {
        querySelector: () => button,
        addEventListener: (_, fn) => { submit = fn; },
        setAttribute: (key, value) => { attrs[key] = value; },
        removeAttribute: (key) => { delete attrs[key]; },
    };
    runInNewContext(script, {
        document: { getElementById: (id) => ({ "risk-analyze": form, "risk-analysis-state": notice })[id] },
        window: { addEventListener: (_, fn) => { pageshow = fn; } },
    });
    let prevented = 0;
    const event = { preventDefault: () => { prevented++; } };
    submit(event);
    assert.equal(prevented, 0, "first submission must remain a native POST");
    assert.equal(button.disabled, true);
    assert.equal(button.textContent, "Агент работает…");
    assert.equal(notice.hidden, false);
    assert.equal(attrs["aria-busy"], "true");
    submit(event);
    assert.equal(prevented, 1);
    pageshow();
    assert.equal(button.disabled, false);
    assert.equal(notice.hidden, true);
    assert.equal(attrs["aria-busy"], undefined);
});

test("unrelated page needs no form", () => {
    runInNewContext(script, { document: { getElementById: () => null } });
});

test("choosing a recipient saves in place and reports only confirmed success", async () => {
    const button = { hidden: false };
    const status = { textContent: "" };
    const draftRecipient = { value: "" };
    const draft = { hidden: true, elements: { namedItem: () => draftRecipient } };
    const draftResult = { hidden: false };
    let submit;
    const form = {
        action: "/recipient",
        querySelector: () => button,
        addEventListener: (event, handler) => { if (event === "submit") submit = handler; },
    };
    let change;
    const recipient = {
        value: "", disabled: false, options: [{}], form,
        addEventListener: (_, handler) => { change = handler; },
    };
    let reply, reject;
    let requests = 0;
    runInNewContext(script, {
        document: { getElementById: (id) => ({
            "risk-recipient": recipient, "risk-recipient-status": status,
            "risk-draft": draft, "risk-draft-result": draftResult,
        })[id] },
        FormData: class extends Map {
            constructor(receivedForm) {
                assert.equal(receivedForm, form);
                super([["recipient_id", recipient.value], ["csrf_token", "token"]]);
            }
        },
        fetch: (url, options) => {
            requests++;
            assert.equal(url, form.action);
            assert.equal(options.method, "POST");
            assert.equal(options.body.get("autosave"), "1");
            assert.equal(options.body.get("recipient_id"), "11");
            assert.equal(options.body.get("csrf_token"), "token");
            return new Promise((resolve, rejectRequest) => {
                reply = resolve;
                reject = rejectRequest;
            });
        },
    });
    assert.equal(button.hidden, true);
    assert.equal(recipient.options[0].disabled, true);
    let prevented = false;
    submit({ preventDefault: () => { prevented = true; } });
    assert.equal(prevented, true);
    await change();
    assert.equal(requests, 0);
    recipient.value = "11";
    const pending = change();
    assert.equal(recipient.disabled, true);
    assert.equal(draft.hidden, true);
    assert.equal(draftResult.hidden, true);
    assert.match(status.textContent, /Сохраняем/);
    await change();
    assert.equal(requests, 1);
    reply({ status: 204 });
    await pending;
    assert.match(status.textContent, /Получатель выбран/);
    assert.equal(recipient.value, "11");
    assert.equal(draft.hidden, false);
    assert.equal(draftRecipient.value, "11");
    assert.equal(recipient.disabled, false);
    const denied = change();
    reply({ status: 409 });
    await denied;
    assert.match(status.textContent, /Получатель недоступен/);
    assert.equal(draft.hidden, true);
    assert.equal(recipient.value, "");
    assert.equal(recipient.disabled, false);
    recipient.value = "11";
    const offline = change();
    reject(new TypeError("Network failure"));
    await offline;
    assert.match(status.textContent, /Не удалось подтвердить сохранение/);
    assert.equal(recipient.value, "");
    assert.equal(recipient.disabled, false);
});

test("answer precedes collapsed history and visible dates are formatted", () => {
    const detail = readFileSync(join(__dirname, "../views/risk_detail.xml"), "utf8");
    const summary = readFileSync(join(__dirname, "../views/risk_summary.xml"), "utf8");
    assert.ok(detail.indexOf("risk-analysis-answer") < detail.indexOf("risk-dialogue-history"));
    assert.match(detail, /<details t-if="history_turns"/);
    assert.doesNotMatch(detail + summary, /t-out="(?:row.deadline|historical_deadline|current_deadline)\.isoformat\(\)"/);
    assert.match(detail, /Выжимка не получена/);
    assert.match(detail, /Проверенный ответ не получен/);
});

test("recipient choice warns about incomplete visibility without implying publication", () => {
    const detail = readFileSync(join(__dirname, "../views/risk_detail.xml"), "utf8");
    assert.match(detail, /<t t-if="not recipients_complete">Список может быть неполным/);
    assert.match(detail, /t-if="recipients is None"/);
    assert.match(detail, /t-elif="not recipients"/);
    assert.match(detail, /t-foreach="recipients"/);
    assert.match(detail, /Подготовить черновик заметки/);
    assert.doesNotMatch(detail, /Проверить получателя/);
});

test("recipient form carries its CSRF token, saved result and open dialogue", () => {
    const detail = readFileSync(join(__dirname, "../views/risk_detail.xml"), "utf8");
    const form = detail.match(/<form\b[^>]*t-att-action="recipient_url"[^>]*>[\s\S]*?<\/form>/)?.[0];
    assert.ok(form);
    assert.match(form, /method="post"/);
    assert.match(form, /name="csrf_token" t-att-value="request\.csrf_token\(\)"/);
    assert.match(form, /name="result_id" t-att-value="analysis_result_id"/);
    assert.match(form, /name="expanded" t-att-value="analysis_expanded"/);
    assert.match(form, /name="dialogue_id" t-att-value="dialogue_id"/);
    assert.match(form, /id="risk-recipient" name="recipient_id"/);
});
