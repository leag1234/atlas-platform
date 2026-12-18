(function (global) {
  "use strict";

  const translations = global.AtlasAccountTranslations;
  const languages = ["fr", "en", "de", "es", "it"];
  const page = document.documentElement.dataset.page;
  const form = document.querySelector('[data-account-form]');
  const fields = document.querySelector('[data-account-fields]');
  const status = document.querySelector('[data-account-status]');
  const statusList = document.querySelector('[data-account-status-list]');
  const continueBox = document.querySelector('[data-account-continue]');
  const languageSelect = document.querySelector('[data-account-language]');
  const deleteButton = document.querySelector('[data-account-delete]');
  const deleteNote = document.querySelector('[data-account-delete-note]');
  const deleteDialog = document.querySelector('[data-account-delete-dialog]');
  const deleteCancelButton = document.querySelector('[data-account-delete-cancel]');
  const deleteConfirmButton = document.querySelector('[data-account-delete-confirm]');
  let selectedLanguage = "en";
  let config = { signup_mode: "off", account_deletion_enabled: false };

  function translate(key) {
    return translations[selectedLanguage][key] || translations.en[key] || key;
  }

  function chooseLanguage() {
    const candidates = global.navigator.languages || [global.navigator.language || "en"];
    for (const candidate of candidates) {
      const language = String(candidate).toLowerCase().split("-")[0];
      if (languages.includes(language)) {
        return language;
      }
    }
    return "en";
  }

  function applyLanguage(language) {
    selectedLanguage = languages.includes(language) ? language : "en";
    document.documentElement.lang = selectedLanguage;
    for (const element of document.querySelectorAll("[data-i18n]")) {
      element.textContent = translate(element.dataset.i18n);
    }
    for (const element of document.querySelectorAll("[data-i18n-label]")) {
      element.setAttribute("aria-label", translate(element.dataset.i18nLabel));
    }
    if (languageSelect) {
      languageSelect.value = selectedLanguage;
    }
  }

  function clearMessages() {
    status.hidden = true;
    statusList.replaceChildren();
  }

  function messageText(message) {
    if (!message || typeof message !== "object") {
      return translate("error.generic");
    }
    const id = String(message.id || "");
    return translations[selectedLanguage]["message." + id] ||
      translations.en["message." + id] ||
      message.text ||
      translate("error.generic");
  }

  function showMessages(messages, isError) {
    if (!Array.isArray(messages) || messages.length === 0) {
      return;
    }
    const items = messages.map(function (message) {
      const item = document.createElement("li");
      const text = document.createElement("span");
      text.textContent = messageText(message);
      item.appendChild(text);
      if (isError) {
        const label = document.createElement("span");
        label.className = "atlas-sr-only";
        label.textContent = translate("error.title");
        item.appendChild(label);
      }
      return item;
    });
    statusList.replaceChildren(...items);
    status.classList.toggle("account-error", Boolean(isError));
    status.hidden = false;
    status.setAttribute("role", isError ? "alert" : "status");
    status.setAttribute("aria-live", "polite");
    if (isError) {
      status.focus();
    }
  }

  function showStatus(key) {
    showMessages([{ id: key, text: translate(key) }], false);
  }

  function setBusy(busy, key) {
    const button = fields && fields.querySelector('button[type="submit"]');
    if (button) {
      button.disabled = busy;
      if (busy) {
        button.dataset.label = button.dataset.label || button.textContent;
        button.textContent = translate("status.loading");
      } else if (button.dataset.label) {
        button.textContent = button.dataset.label;
      }
    }
    if (busy && key) {
      showStatus(key);
    }
  }

  function inputName(node) {
    return node.attributes && String(node.attributes.name || "");
  }

  function nodeLabel(node, fallback) {
    const label = node.meta && node.meta.label;
    const source = label && typeof label === "object" ? label.text : label;
    const text = String(source || fallback || "");
    const id = label && typeof label === "object" ? String(label.id || "") : "";
    const key = id
      ? translations[selectedLanguage][id] || translations.en[id]
        ? id
        : "message." + id
      : "";
    return key && (translations[selectedLanguage][key] || translations.en[key])
      ? translations[selectedLanguage][key] || translations.en[key]
      : text;
  }

  function renderNode(node) {
    if (node.type !== "input" || !inputName(node)) {
      return null;
    }
    const attributes = node.attributes || {};
    const type = attributes.type || "text";
    if (type === "submit") {
      const button = document.createElement("button");
      button.type = "submit";
      button.name = String(attributes.name);
      button.value = String(attributes.value || "");
      button.textContent = nodeLabel(node, attributes.value || attributes.name);
      return button;
    }
    if (type === "hidden") {
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = String(attributes.name);
      input.value = attributes.value || "";
      return input;
    }

    const wrapper = document.createElement("div");
    wrapper.className = "account-field";
    const input = document.createElement("input");
    input.name = String(attributes.name);
    input.id = "field-" + input.name.replace(/[^a-zA-Z0-9_-]/g, "-");
    input.type = type;
    input.value = attributes.value || "";
    input.autocomplete = attributes.autocomplete || "off";
    if (attributes.disabled) {
      input.disabled = true;
    }
    if (attributes.required) {
      input.required = true;
    }

    const label = document.createElement("label");
    label.setAttribute("for", input.id);
    label.textContent = nodeLabel(node, attributes.name);
    wrapper.append(label, input);

    for (const message of node.messages || []) {
      const error = document.createElement("p");
      error.className = "account-note account-error";
      error.textContent = messageText(message);
      wrapper.appendChild(error);
    }
    return wrapper;
  }

  function renderFlow(flow) {
    fields.replaceChildren();
    const hidden = [];
    const visible = [];
    let submitElement = null;
    for (const node of flow.ui.nodes || []) {
      const element = renderNode(node);
      if (!element) {
        continue;
      }
      if (element.type === "hidden") {
        hidden.push(element);
      } else if (element.type === "submit") {
        submitElement = submitElement || element;
      } else {
        visible.push(element);
      }
    }
    if (submitElement) {
      if (!submitElement.dataset.label) {
        submitElement.dataset.label = submitElement.textContent;
      }
      visible.push(submitElement);
    }
    fields.append(...hidden, ...visible);
    clearMessages();
    showMessages(flow.ui.messages || [], false);
  }

  function flowPath() {
    const names = {
      "sign-up": "registration",
      "sign-in": "login",
      verification: "verification",
      recovery: "recovery",
      settings: "settings"
    };
    return "self-service/" + names[page] + "/flows";
  }

  function submitPath() {
    const names = {
      "sign-up": "registration",
      "sign-in": "login",
      verification: "verification",
      recovery: "recovery",
      settings: "settings"
    };
    return "self-service/" + names[page];
  }

  async function requestJson(url, options) {
    const response = await fetch(url, options);
    let body = null;
    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      body = await response.json();
    }
    return { response, body };
  }

  // Where to go once signed in: a path of this site only, never another site.
  function returnTo() {
    const value = new URLSearchParams(global.location.search).get("return_to") || "/";
    return value.startsWith("/") && !value.startsWith("//") && !value.startsWith("/\\") ? value : "/";
  }

  // The sign-in form of a server without self-service accounts: its members (the names an
  // operator created) sign in here too, checked by the front door.
  let gateOnly = false;
  function renderGateForm() {
    gateOnly = true;
    for (const link of document.querySelectorAll(".account-links a[href*='sign-up'], .account-links a[href*='recovery']")) {
      link.closest("li").hidden = true;
    }
    renderFlow({ ui: { nodes: [
      { type: "input", attributes: { name: "identifier", type: "text", required: true, autocomplete: "username" }, meta: { label: { id: "field.identifier" } } },
      { type: "input", attributes: { name: "password", type: "password", required: true, autocomplete: "current-password" }, meta: { label: { id: "1070001" } } },
      { type: "input", attributes: { name: "method", type: "submit", value: "password" }, meta: { label: { id: "1040002" } } }
    ] } });
  }

  // A page opened without its flow starts one: the address alone is enough to sign in.
  async function startFlow() {
    const kind = { "sign-in": "login", "sign-up": "registration", recovery: "recovery", verification: "verification" }[page];
    if (!kind) return null;
    const after = page === "sign-in" ? "?return_to=" + encodeURIComponent(global.location.origin + returnTo()) : "";
    try {
      const { response, body } = await requestJson("/account/api/self-service/" + kind + "/browser" + after, {
        credentials: "include",
        headers: { Accept: "application/json" }
      });
      if (response.ok && body && body.id) {
        const url = new URL(global.location.href);
        url.searchParams.set("flow", body.id);
        global.history.replaceState(null, "", url);
        return body;
      }
      if (response.status === 400 && body && body.error && body.error.id === "session_already_available") {
        global.location.assign(returnTo());
        return null;
      }
    } catch (error) {
      // No self-service accounts on this server: handled below.
    }
    if (page === "sign-in") renderGateForm();
    else showMessages([{ id: "error.missing-flow", text: translate("error.missing-flow") }], true);
    return null;
  }

  async function gateSignIn(identifier, password) {
    const response = await fetch("/account/gate/sign-in", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ identifier, password })
    });
    if (response.ok) {
      global.location.assign(returnTo());
      return true;
    }
    return false;
  }

  async function loadFlow() {
    const flowId = new URLSearchParams(global.location.search).get("flow");
    if (!flowId) {
      setBusy(true, "status.loading");
      try {
        const started = await startFlow();
        if (started) {
          renderFlow(started);
          if (page === "sign-up") await prepareSignup(started);
        }
      } finally {
        setBusy(false);
      }
      return;
    }
    setBusy(true, "status.loading");
    try {
      const { response, body } = await requestJson("/account/api/" + flowPath() + "?id=" + encodeURIComponent(flowId), {
        credentials: "include",
        headers: { Accept: "application/json" }
      });
      if (!response.ok || !body) {
        showMessages([{ id: "status.flow", text: translate("status.flow") }], true);
        return;
      }
      renderFlow(body);
      if (page === "sign-up") {
        await prepareSignup(body);
      }
    } catch (error) {
      showMessages([{ id: "status.network", text: translate("status.network") }], true);
    } finally {
      setBusy(false);
    }
  }

  function solveChallenge(challenge) {
    return new Promise(function (resolve, reject) {
      const worker = new Worker("/account/js/altcha-worker.js");
      const timeout = setTimeout(function () {
        worker.terminate();
        reject(new Error("worker_timeout"));
      }, 30000);
      worker.onmessage = function (event) {
        clearTimeout(timeout);
        worker.terminate();
        if (event.data && event.data.error) {
          reject(new Error(event.data.error));
          return;
        }
        resolve(event.data);
      };
      worker.onerror = function (event) {
        clearTimeout(timeout);
        worker.terminate();
        reject(new Error(event.message || "worker_error"));
      };
      worker.postMessage(challenge);
    });
  }

  async function prepareSignup(flow) {
    const hasInvitation = (flow.ui.nodes || []).some(function (node) {
      return node.type === "input" && node.attributes && String(node.attributes.name || "") === "invitation_code";
    });
    if (config.signup_mode === "invite" && !hasInvitation) {
      const wrapper = document.createElement("div");
      wrapper.className = "account-field";
      const input = document.createElement("input");
      input.id = "field-invitation_code";
      input.name = "invitation_code";
      input.autocomplete = "one-time-code";
      const label = document.createElement("label");
      label.setAttribute("for", input.id);
      label.textContent = translate("field.invitation");
      wrapper.append(label, input);
      const submit = fields.querySelector('button[type="submit"]');
      if (submit) {
        fields.insertBefore(wrapper, submit);
      } else {
        fields.appendChild(wrapper);
      }
    }
    showStatus("status.solving");
    const { response, body } = await requestJson("/account/hook/challenge", { credentials: "include" });
    if (!response.ok || !body) {
      throw new Error("challenge_unavailable");
    }
    const solution = await solveChallenge(body);
    const holder = document.createElement("input");
    holder.type = "hidden";
    holder.name = "altcha";
    holder.value = JSON.stringify(solution.payload);
    const submit = fields.querySelector('button[type="submit"]');
    if (submit) {
      fields.insertBefore(holder, submit);
    } else {
      fields.appendChild(holder);
    }
    clearMessages();
  }

  function collectValues(submitter) {
    const method = page === "sign-up" ? "password" : page === "sign-in" ? "password" : "code";
    const values = {};
    const csrf = fields.querySelector('[name="csrf_token"]');
    if (csrf) {
      values.csrf_token = csrf.value;
    }
    for (const input of fields.querySelectorAll("input:not([type='hidden'])")) {
      values[input.name] = input.value;
    }
    if (submitter && submitter.name) {
      values[submitter.name] = submitter.value;
    }
    const transient = {};
    for (const name of ["invitation_code"]) {
      const input = fields.querySelector('[name="' + name + '"]');
      if (input) {
        transient[name] = input.value;
      }
    }
    const altcha = fields.querySelector('[name="altcha"]');
    if (altcha && altcha.value) {
      transient.altcha = JSON.parse(altcha.value);
    }
    if (Object.keys(transient).length) {
      values.transient_payload = transient;
    }
    return values;
  }

  function continueUrl(step) {
    if (step && step.action === "show_verification_ui") {
      // Kratos gives the verification flow (id and its UI url); the page needs that flow id.
      const flow = step.flow || {};
      const url = new URL(flow.url || "/account/pages/verification", global.location.origin);
      if (flow.id && !url.searchParams.get("flow")) {
        url.searchParams.set("flow", flow.id);
      }
      if (url.origin !== global.location.origin) {
        return null;
      }
      return url.pathname + url.search;
    }
    return null;
  }

  function showContinue(flow) {
    const steps = flow.continue_with || [];
    const target = steps.map(continueUrl).find(Boolean);
    if (!target) {
      return;
    }
    continueBox.replaceChildren();
    const text = document.createElement("p");
    text.textContent = translate("status.continue");
    const link = document.createElement("a");
    link.href = target;
    link.textContent = translate("verification.title");
    continueBox.append(text, link);
    continueBox.hidden = false;
  }

  async function showVerifiedNextStep() {
    if (!continueBox) {
      return;
    }
    let active = false;
    try {
      const response = await fetch("/account/api/sessions/whoami", {
        credentials: "include",
        headers: { Accept: "application/json" }
      });
      active = response.ok && Boolean((await response.json()).active);
    } catch (error) {
      active = false;
    }
    continueBox.replaceChildren();
    const link = document.createElement("a");
    link.href = active ? "/" : "/account/api/self-service/login/browser";
    link.textContent = translate(active ? "verification.continue" : "verification.sign-in");
    continueBox.append(link);
    continueBox.hidden = false;
  }

  async function submitFlow(event) {
    event.preventDefault();
    const values = collectValues(event.submitter);
    if (gateOnly) {
      setBusy(true, "status.loading");
      try {
        if (!(await gateSignIn(values.identifier || "", values.password || ""))) {
          showMessages([{ id: "4000006", text: translate("message.4000006") }], true);
        }
      } catch (error) {
        showMessages([{ id: "status.network", text: translate("status.network") }], true);
      } finally {
        setBusy(false);
      }
      return;
    }
    const flowId = new URLSearchParams(global.location.search).get("flow");
    if (!flowId) {
      showMessages([{ id: "error.missing-flow", text: translate("error.missing-flow") }], true);
      return;
    }
    const csrf = fields.querySelector('[name="csrf_token"]');
    setBusy(true, "status.loading");
    try {
      const { response, body } = await requestJson(
        "/account/api/" + submitPath() + "?flow=" + encodeURIComponent(flowId),
        {
          method: "POST",
          credentials: "include",
          redirect: "follow",
          headers: {
            Accept: "application/json",
            "Content-Type": "application/json",
            "X-CSRF-Token": csrf ? csrf.value : ""
          },
          body: JSON.stringify(values)
        }
      );
      // A member created by an operator has no self-service account: the front door knows them.
      if (page === "sign-in" && !response.ok && (await gateSignIn(values.identifier || "", values.password || ""))) {
        return;
      }
      // A successful sign-up answers with the session and continue_with (no form):
      // the verification step comes first, whatever the shape of the body.
      const verification = body && page === "sign-up"
        ? (body.continue_with || []).map(continueUrl).find(Boolean)
        : null;
      if (response.ok && verification) {
        global.location.assign(verification);
      } else if (response.redirected && response.url) {
        global.location.assign(response.url);
      } else if (body && body.ui) {
        renderFlow(body);
        showContinue(body);
        if (response.ok) {
          if (page === "verification") {
            showStatus("status.verified");
            await showVerifiedNextStep();
          }
          if (page === "recovery") showStatus("status.recovery");
          if (page === "settings") showStatus("status.password");
        }
      } else if (response.ok) {
        global.location.assign("/account/pages/settings");
      } else {
        showMessages([{ id: "status.flow", text: translate("status.flow") }], true);
      }
    } catch (error) {
      showMessages([{ id: "status.network", text: translate("status.network") }], true);
    } finally {
      setBusy(false);
    }
  }

  async function initialize() {
    applyLanguage(chooseLanguage());
    if (languageSelect) {
      languageSelect.addEventListener("change", function () {
        applyLanguage(languageSelect.value);
      });
    }
    try {
      const response = await fetch("/account/config.json", { credentials: "include" });
      if (response.ok) {
        config = await response.json();
      }
    } catch (error) {
      config = { signup_mode: "off", account_deletion_enabled: false };
    }
    if (deleteButton) {
      deleteButton.disabled = !config.account_deletion_enabled;
      deleteNote.hidden = Boolean(config.account_deletion_enabled);
      if (deleteDialog && deleteDialog.open) {
        deleteDialog.close();
      }
      deleteButton.addEventListener("click", function () {
        if (deleteDialog && config.account_deletion_enabled) deleteDialog.showModal();
      });
    }
    if (deleteCancelButton && deleteDialog) {
      deleteCancelButton.addEventListener("click", function () {
        deleteDialog.close();
      });
    }
    if (deleteConfirmButton) {
      deleteConfirmButton.addEventListener("click", deleteAccount);
    }
    if (form) {
      form.addEventListener("submit", submitFlow);
      await loadFlow();
    }
  }

  async function deleteAccount() {
    if (!config.account_deletion_enabled) return;
    deleteConfirmButton.disabled = true;
    showStatus("delete.status");
    try {
      const response = await fetch("/account/hook/delete", {
        method: "POST",
        credentials: "include",
        headers: { Accept: "application/json" }
      });
      if (response.status === 204) {
        global.location.assign("/account/pages/goodbye");
        return;
      }
      showMessages([{ id: "delete.error", text: translate("delete.error") }], true);
    } catch (error) {
      showMessages([{ id: "delete.error", text: translate("delete.error") }], true);
    } finally {
      deleteConfirmButton.disabled = false;
      if (deleteDialog && deleteDialog.open) deleteDialog.close();
    }
  }

  global.AtlasAccount = {
    applyLanguage,
    chooseLanguage,
    collectValues,
    continueUrl,
    messageText,
    prepareSignup,
    renderNode,
    renderFlow,
    showVerifiedNextStep,
    showMessages,
    nodeLabel,
    translate
  };

  initialize();
}(window));
