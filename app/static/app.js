import { ago, h, toast } from "./dom.js";
import { checksTable, driftRow, latencyChart, shapeTree, stateBadge } from "./views.js";

const root = document.getElementById("app");
const state = { user: null, monitors: [], selected: null, detail: null, adding: false, tab: "tree", busy: false };
let source = null;

async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch(`/api${path}`, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body && JSON.stringify(body),
    });
  } catch {
    throw new Error("Cannot reach the server");
  }
  const isJson = response.headers.get("content-type")?.includes("json");
  const data = response.status === 204 ? null : isJson ? await response.json() : await response.text();
  if (response.ok) return data;
  if (response.status === 401 && state.user) signedOut();
  // Validation errors arrive as a list; show the first in plain words.
  const detail = data?.detail;
  const message = Array.isArray(detail) ? detail[0].msg.replace(/^Value error, /, "") : detail;
  throw new Error(message || "Something went wrong");
}

// --- login ------------------------------------------------------------------

function signedOut() {
  source?.close();
  source = null;
  Object.assign(state, { user: null, monitors: [], selected: null, detail: null, adding: false });
  showLogin();
}

function showLogin(registering = false) {
  const error = h("p", { class: "error", role: "alert" });
  const submit = h("button", { class: "primary" }, registering ? "Create account" : "Log in");
  const form = h("form", {
    onsubmit: async (event) => {
      event.preventDefault();
      submit.disabled = true;
      error.textContent = "";
      try {
        const body = Object.fromEntries(new FormData(form));
        state.user = await api(`/auth/${registering ? "register" : "login"}`, "POST", body);
        await start();
      } catch (problem) {
        error.textContent = problem.message;
        submit.disabled = false;
      }
    },
  },
  h("h2", {}, registering ? "Create your account" : "Log in"),
  h("label", {}, "Email", h("input", { name: "email", type: "email", required: true, autocomplete: "email" })),
  h("label", {}, "Password", h("input", {
    name: "password", type: "password", required: true, minlength: 8, maxlength: 128,
    autocomplete: registering ? "new-password" : "current-password",
  })),
  registering && h("p", { class: "muted" }, "Use at least 8 characters."),
  error, submit,
  h("p", { class: "muted" }, registering ? "Already have an account? " : "New here? ",
    h("button", { type: "button", class: "link", onclick: () => showLogin(!registering) },
      registering ? "Log in" : "Create an account")));

  root.replaceChildren(h("div", { class: "auth" },
    h("section", { class: "pitch" },
      h("h1", {}, "Know when an API changes under you"),
      h("p", {}, "ContractPulse learns what an API normally returns, then tells you which changes would break your code."),
      h("pre", {}, "{\n", h("del", {}, '-  "id": 1042,\n'), h("ins", {}, '+  "id": "ord_1042",\n'),
        '   "total": 86.50\n}')),
    form));
}

// --- data -------------------------------------------------------------------

async function loadList() {
  state.monitors = await api("/monitors");
  if (!state.monitors.some((m) => m.id === state.selected)) {
    state.selected = state.monitors[0]?.id ?? null;
    state.detail = null;
  }
}

async function loadDetail() {
  const id = state.selected;
  const detail = id === null ? null : await api(`/monitors/${id}`);
  if (id === state.selected) state.detail = detail; // ignore answers for a monitor we left
}

async function refresh() {
  await loadList();
  await loadDetail();
  // Redrawing would wipe a half-filled form, so wait until it is closed.
  if (!state.adding) render();
}

let queued = false;
function refreshSoon() {
  if (queued) return;
  queued = true;
  setTimeout(async () => {
    queued = false;
    try {
      if (state.user) await refresh();
    } catch (error) {
      if (state.user) toast(error.message);
    }
  }, 150);
}

async function start() {
  await refresh();
  render();
  source = new EventSource("/api/events");
  source.onmessage = refreshSoon;
  source.onopen = refreshSoon; // catch up on anything missed while disconnected
}

/** Run a user action with the buttons disabled, then show the result. */
async function act(work, done) {
  if (state.busy) return;
  state.busy = true;
  render();
  try {
    const detail = await work();
    if (detail?.checks && detail.id === state.selected) state.detail = detail;
    await loadList();
    if (done) toast(done);
  } catch (error) {
    if (state.user) toast(error.message);
  } finally {
    state.busy = false;
    if (state.user) render();
  }
}

async function select(id) {
  Object.assign(state, { selected: id, detail: null, adding: false, tab: "tree" });
  render();
  try {
    await loadDetail();
    render();
  } catch (error) {
    if (state.user) toast(error.message);
  }
}

async function create(body) {
  const monitor = await api("/monitors", "POST", body);
  Object.assign(state, { selected: monitor.id, detail: null, adding: false, tab: "tree" });
  await refresh();
}

// --- main screen ------------------------------------------------------------

function sidebar() {
  return h("nav", { class: "side", "aria-label": "Monitors" },
    h("button", { class: "primary", onclick: () => { state.adding = true; render(); } }, "Add an API"),
    h("ul", {}, state.monitors.map((m) => h("li", {},
      h("button", { "aria-current": String(m.id === state.selected && !state.adding), onclick: () => select(m.id) },
        h("span", { class: "name" }, m.name), stateBadge(m))))));
}

function addForm() {
  const error = h("p", { class: "error", role: "alert" });
  const submit = h("button", { class: "primary" }, "Start monitoring");
  const attempt = async (body) => {
    submit.disabled = true;
    error.textContent = "";
    try {
      await create(body);
    } catch (problem) {
      error.textContent = problem.message;
      submit.disabled = false;
    }
  };
  const form = h("form", {
    class: "panel new",
    onsubmit: (event) => {
      event.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      attempt({ ...data, interval_seconds: Number(data.interval_seconds), learning_checks: Number(data.learning_checks) });
    },
  },
  h("h2", {}, "Add an API"),
  h("label", {}, "Name", h("input", { name: "name", required: true, maxlength: 80, placeholder: "Orders API" })),
  h("label", {}, "URL that returns JSON", h("input", {
    name: "url", required: true, maxlength: 2000, inputmode: "url", placeholder: "https://api.example.com/orders",
  })),
  h("div", { class: "pair" },
    h("label", {}, "Check every", h("select", { name: "interval_seconds" },
      [["30 seconds", 30], ["5 minutes", 300], ["1 hour", 3600], ["1 day", 86400]].map(([label, value]) =>
        h("option", { value, selected: value === 300 }, label)))),
    h("label", {}, "Checks to learn from", h("input", {
      name: "learning_checks", type: "number", min: 1, max: 20, value: 3, required: true,
    }))),
  error,
  h("div", { class: "row" }, submit,
    state.monitors.length > 0 && h("button", { type: "button", onclick: () => { state.adding = false; render(); } }, "Cancel")));

  return [form, h("section", { class: "panel demo new" },
    h("h2", {}, "No API to hand?"),
    h("p", { class: "muted" }, "Try the built-in orders API. You can release new versions of it and watch what gets caught."),
    h("div", {}, h("button", {
      onclick: () => attempt({ name: "Demo orders API", url: "demo://orders", interval_seconds: 30, learning_checks: 2 }),
    }, "Use the demo API")))];
}

function contractPanel(detail, open) {
  if (!detail.shape) return null;
  const output = h("pre", { class: "out", tabindex: 0 }, "Loading…");
  const kinds = { tree: "Fields", pydantic: "Pydantic", "json-schema": "JSON Schema" };
  if (state.tab !== "tree") {
    api(`/monitors/${detail.id}/export/${state.tab}`)
      .then((data) => (output.textContent = typeof data === "string" ? data : JSON.stringify(data, null, 2)))
      .catch((error) => (output.textContent = error.message));
  }
  const latest = detail.contracts[0];
  return h("section", { class: "panel" },
    h("div", { class: "row between" },
      h("h2", {}, `Contract v${latest.major}.${latest.minor}`),
      h("div", { class: "tabs" }, Object.entries(kinds).map(([key, label]) =>
        h("button", { "aria-pressed": String(state.tab === key), onclick: () => { state.tab = key; render(); } }, label)))),
    state.tab === "tree" ? shapeTree(detail.shape, open) : [output,
      h("div", {}, h("button", {
        onclick: () => navigator.clipboard.writeText(output.textContent)
          .then(() => toast("Copied"), () => toast("Your browser blocked copying")),
      }, "Copy"))],
    detail.contracts.length > 1 && h("details", {}, h("summary", {}, "Earlier versions"),
      h("ul", {}, detail.contracts.map((c) =>
        h("li", {}, `v${c.major}.${c.minor}: ${c.note}, ${ago(c.created_at)}`)))));
}

function monitorView(detail) {
  const open = detail.drifts.filter((d) => d.status === "open");
  const past = detail.drifts.filter((d) => d.status !== "open");
  const post = (action, done) => () => act(() => api(`/monitors/${detail.id}/${action}`, "POST"), done);
  const isLearning = detail.samples_learned < detail.learning_checks;
  const emptyText = isLearning
    ? `Learning what is normal. ${detail.learning_checks - detail.samples_learned} more successful checks to go.`
    : "Nothing has changed since this contract was agreed.";

  return [
    h("header", { class: "head" },
      h("div", { class: "row between" }, h("h1", {}, detail.name), stateBadge(detail)),
      h("p", { class: "mono muted url" }, detail.url),
      detail.last_error && h("p", { class: "error" }, detail.last_error),
      h("div", { class: "row" },
        h("button", { onclick: post("check"), disabled: state.busy }, "Check now"),
        h("button", {
          disabled: state.busy,
          onclick: () => act(async () => {
            await api(`/monitors/${detail.id}`, "PATCH", { enabled: !detail.enabled });
            return api(`/monitors/${detail.id}`);
          }),
        }, detail.enabled ? "Pause" : "Resume"),
        h("button", {
          disabled: state.busy,
          onclick: () => confirm(`Delete "${detail.name}" and its history?`) && act(async () => {
            await api(`/monitors/${detail.id}`, "DELETE");
            await loadList();
            await loadDetail();
          }, "Deleted"),
        }, "Delete"),
        h("span", { class: "muted" }, `Last checked ${ago(detail.last_checked_at)}`))),

    detail.demo_release && h("section", { class: "panel demo" },
      h("div", { class: "row between" },
        h("p", {}, "The demo API is on ", h("strong", {}, detail.demo_release)),
        h("button", { onclick: post("demo-release"), disabled: state.busy || isLearning }, "Release next version"))),

    h("section", { class: "panel" },
      h("div", { class: "row between" },
        h("h2", {}, open.length ? `Open changes (${open.length})` : "Open changes"),
        open.length > 0 && h("button", {
          class: "primary", disabled: state.busy, onclick: post("accept", "New contract saved"),
        }, "Accept as new contract")),
      open.length ? h("ul", {}, open.map(driftRow)) : h("p", { class: "muted" }, emptyText),
      past.length > 0 && h("details", {}, h("summary", {}, `Past changes (${past.length})`),
        h("ul", {}, past.map(driftRow)))),

    contractPanel(detail, open),

    detail.checks.length > 0 && h("section", { class: "panel" },
      h("h2", {}, "Response time"),
      latencyChart(detail.checks),
      h("details", {}, h("summary", {}, `Recent checks (${detail.checks.length})`), checksTable(detail.checks))),
  ];
}

function render() {
  // Live updates redraw the page, so keep opened sections open.
  const opened = new Set([...root.querySelectorAll("details[open] > summary")].map((s) => s.textContent.split(" (")[0]));

  const content = state.adding || !state.monitors.length ? addForm()
    : state.detail ? monitorView(state.detail) : h("p", { class: "muted" }, "Loading…");
  root.replaceChildren(
    h("header", { class: "top" },
      h("img", { src: "/static/icon.svg", alt: "" }), h("strong", {}, "ContractPulse"),
      h("span", { class: "who muted" }, state.user.email),
      h("button", { onclick: () => api("/auth/logout", "POST").then(signedOut, (e) => toast(e.message)) }, "Log out")),
    h("div", { class: "shell" }, sidebar(), h("main", {}, [content].flat().filter(Boolean))));

  for (const summary of root.querySelectorAll("details > summary")) {
    if (opened.has(summary.textContent.split(" (")[0])) summary.parentElement.open = true;
  }
}

try {
  state.user = await api("/auth/me");
  await start();
} catch {
  if (!state.user) showLogin();
  else toast("Could not load your monitors. Reload to try again.");
}
