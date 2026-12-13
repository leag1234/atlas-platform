import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";

const accountPath = new URL("../infra/account-ui/js/account.js", import.meta.url);
const translationsPath = new URL("../infra/account-ui/js/translations.js", import.meta.url);
const workerPath = new URL("../infra/account-ui/js/altcha-worker.js", import.meta.url);

async function loadRenderer(elements = {}) {
  const context = {
    window: {},
    document: {
      documentElement: { dataset: { page: "settings" } },
      querySelector(selector) {
        return context.elements[selector] || null;
      },
      querySelectorAll: () => [],
      createElement: () => ({
        style: {},
        dataset: {},
        setAttribute() {},
        appendChild() {},
      }),
    },
    navigator: { languages: ["fr"] },
    location: { search: "" },
    URLSearchParams,
    Worker: function () {},
    setTimeout,
    clearTimeout,
    fetch: async () => ({ ok: false }),
  };
  context.window = context;
  context.elements = elements;
  context.self = context;
  vm.createContext(context);
  vm.runInContext(await readFile(translationsPath, "utf8"), context);
  vm.runInContext(await readFile(accountPath, "utf8"), context);
  return context;
}

test("Kratos object labels use their text and translation id", async () => {
  const context = await loadRenderer();
  const account = context.window.AtlasAccount;
  assert.equal(
    account.nodeLabel(
      { meta: { label: { id: "unknown", text: "Password" } } },
      "fallback"
    ),
    "Password"
  );
  assert.equal(
    account.nodeLabel({ meta: { label: { id: "unknown", text: "E-mail" } } }, "fallback"),
    "E-mail"
  );
  assert.equal(account.nodeLabel({}, "fallback"), "fallback");
});

test("known Kratos label ids are translated in the selected language", async () => {
  const context = await loadRenderer();
  const account = context.window.AtlasAccount;
  assert.equal(
    account.nodeLabel(
      { meta: { label: { id: "1050001", text: "E-mail address" } } },
      "fallback"
    ),
    "Adresse e-mail"
  );
  assert.equal(
    account.nodeLabel(
      { meta: { label: { id: "1050002", text: "Password" } } },
      "fallback"
    ),
    "Mot de passe"
  );
  assert.equal(
    account.nodeLabel(
      { meta: { label: { id: "1070011", text: "Verification code" } } },
      "fallback"
    ),
    "Code de vérification"
  );
  assert.equal(
    account.nodeLabel(
      { meta: { label: { id: "1070009", text: "Continue" } } },
      "fallback"
    ),
    "Continuer"
  );
  assert.equal(
    account.nodeLabel(
      { meta: { label: { id: "1010022", text: "Sign in with password" } } },
      "fallback"
    ),
    "Se connecter avec un mot de passe"
  );
});

test("renderFlow keeps one submit node and collectValues carries CSRF in JSON", async () => {
  const form = {
    children: [],
    replaceChildren(...nodes) {
      this.children = nodes;
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    querySelector(selector) {
      return selector === '[name="csrf_token"]'
        ? { value: "csrf-1" }
        : null;
    },
    querySelectorAll() {
      return [];
    },
  };
  const context = await loadRenderer({
    "[data-account-fields]": form,
    "[data-account-status]": {
      setAttribute() {},
      classList: { toggle() {} },
    },
    "[data-account-status-list]": {
      replaceChildren() {},
    },
  });
  const account = context.window.AtlasAccount;
  account.renderFlow({
    ui: {
      nodes: [
        {
          type: "input",
          attributes: { name: "csrf_token", type: "hidden", value: "csrf-1" },
        },
        {
          type: "input",
          attributes: { name: "password", type: "submit", value: "password" },
          meta: { label: { id: "1040001", text: "Sign up" } },
        },
        {
          type: "input",
          attributes: { name: "password", type: "submit", value: "password" },
          meta: { label: { id: "1040001", text: "Sign up" } },
        },
      ],
      messages: [],
    },
  });
  assert.equal(form.children.filter((node) => node.type === "submit").length, 1);
  assert.equal(
    form.children.find((node) => node.type === "submit").textContent,
    "Créer un compte"
  );
  assert.deepEqual({ ...account.collectValues({ name: "code", value: "code" }) }, {
    csrf_token: "csrf-1",
    code: "code",
  });
});

test("submit nodes render as buttons and worker replies with self.postMessage", async () => {
  const context = await loadRenderer();
  const account = context.window.AtlasAccount;
  const button = account.renderNode({
    type: "input",
    attributes: { name: "password", type: "submit", value: "password" },
    meta: { label: { id: "action.save", text: "Save" } },
  });
  assert.equal(button.tagName, undefined);
  assert.equal(button.type, "submit");
  assert.equal(button.textContent, "Enregistrer");

  const messages = [];
  const workerContext = {
    global: null,
    addEventListener: (type, listener) => {
      assert.equal(type, "message");
      workerContext.listener = listener;
    },
    crypto: globalThis.crypto,
    TextEncoder,
  };
  workerContext.global = workerContext;
  workerContext.self = workerContext;
  workerContext.postMessage = (message) => messages.push(message);
  vm.createContext(workerContext);
  vm.runInContext(await readFile(workerPath, "utf8"), workerContext);
  const challenge = {
    algorithm: "SHA-256",
    challenge: createHash("sha256").update("worker-salt0").digest("hex"),
    maxnumber: 1,
    salt: "worker-salt",
    signature: "test-signature",
  };
  await workerContext.listener({ data: challenge });
  assert.equal(messages.length, 1);
  assert.equal(messages[0].payload.number, 0);
  assert.equal(messages[0].fields.number, "0");
});

test("signup preparation solves the challenge and inserts the ALTCHA field", async () => {
  const fields = {
    children: [],
    querySelector(selector) {
      if (selector === 'button[type="submit"]') {
        return context.submit;
      }
      return null;
    },
    insertBefore(node, reference) {
      const index = this.children.indexOf(reference);
      if (index === -1) {
        this.children.push(node);
      } else {
        this.children.splice(index, 0, node);
      }
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
  };
  const context = await loadRenderer({
    "[data-account-fields]": fields,
    "[data-account-status]": {
      setAttribute() {},
      classList: { toggle() {} },
    },
    "[data-account-status-list]": {
      replaceChildren() {},
    },
  });
  context.submit = { type: "submit" };
  context.document.documentElement.dataset.page = "sign-up";
  context.fetch = async (url) => {
    assert.equal(url, "/account/hook/challenge");
    return {
      ok: true,
      headers: { get: () => "application/json" },
      json: async () => ({
        algorithm: "SHA-256",
        challenge: createHash("sha256").update("signup-salt0").digest("hex"),
        maxnumber: 1,
        salt: "signup-salt",
        signature: "test-signature",
      }),
    };
  };
  context.Worker = function () {
    const worker = {
      listener: null,
      onmessage: null,
      postMessage() {
        setTimeout(() => worker.onmessage({
          data: {
            payload: {
              algorithm: "SHA-256",
              challenge: createHash("sha256").update("signup-salt0").digest("hex"),
              number: 0,
              salt: "signup-salt",
              signature: "test-signature",
            },
          },
        }), 0);
      },
      terminate() {},
    };
    return worker;
  };

  const preparation = context.window.AtlasAccount.prepareSignup({
    ui: { nodes: [] },
  });
  await new Promise((resolve) => setTimeout(resolve, 0));
  const altcha = fields.children.find((node) => node.name === "altcha");
  assert.equal(altcha, undefined);
  assert.equal(fields.children.length, 0);
  await preparation;

  const holder = fields.children.find((node) => node.name === "altcha");
  assert.equal(holder.type, "hidden");
  assert.deepEqual(JSON.parse(holder.value), {
    algorithm: "SHA-256",
    challenge: createHash("sha256").update("signup-salt0").digest("hex"),
    number: 0,
    salt: "signup-salt",
    signature: "test-signature",
  });
});
