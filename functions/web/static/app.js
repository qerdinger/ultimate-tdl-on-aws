"use strict";

const { region, userPoolClientId, apiUrl } = window.APP_CONFIG;
const COGNITO_URL = `https://cognito-idp.${region}.amazonaws.com/`;
const SESSION_KEY = "todo.session";

const $ = (sel) => document.querySelector(sel);

// --- Cognito (plain JSON API calls, no SDK) ---------------------------------

async function cognito(action, payload) {
  const res = await fetch(COGNITO_URL, {
    method: "POST",
    headers: {
      "Content-Type": "application/x-amz-json-1.1",
      "X-Amz-Target": `AWSCognitoIdentityProviderService.${action}`,
    },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.message || `${action} failed`);
    err.code = (data.__type || "").split("#").pop();
    throw err;
  }
  return data;
}

let session = loadSession();

// End-to-end encryption state (see vault.js). The unlocked data key lives only
// in memory: reloading the page or signing out means unlocking again.
let dataKey = null;
let vaultRecord = null;
let userId = "";

function loadSession() {
  try {
    return JSON.parse(localStorage.getItem(SESSION_KEY));
  } catch {
    return null;
  }
}

function setSession(result, previousRefreshToken) {
  session = {
    accessToken: result.AccessToken,
    idToken: result.IdToken,
    // Refreshing doesn't return a new refresh token, so keep the old one
    refreshToken: result.RefreshToken || previousRefreshToken,
    expiresAt: Date.now() + result.ExpiresIn * 1000,
  };
  localStorage.setItem(SESSION_KEY, JSON.stringify(session));
}

function clearSession() {
  session = null;
  dataKey = null;
  vaultRecord = null;
  localStorage.removeItem(SESSION_KEY);
}

function jwtClaims(token) {
  const payload = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
  return JSON.parse(atob(payload));
}

async function signIn(email, password) {
  const r = await cognito("InitiateAuth", {
    AuthFlow: "USER_PASSWORD_AUTH",
    ClientId: userPoolClientId,
    AuthParameters: { USERNAME: email, PASSWORD: password },
  });
  if (!r.AuthenticationResult) throw new Error(`Unsupported sign-in challenge: ${r.ChallengeName}`);
  setSession(r.AuthenticationResult);
}

async function accessToken() {
  if (Date.now() > session.expiresAt - 60_000) {
    const r = await cognito("InitiateAuth", {
      AuthFlow: "REFRESH_TOKEN_AUTH",
      ClientId: userPoolClientId,
      AuthParameters: { REFRESH_TOKEN: session.refreshToken },
    });
    setSession(r.AuthenticationResult, session.refreshToken);
  }
  return session.accessToken;
}

// --- API --------------------------------------------------------------------

class SessionExpired extends Error {}

async function api(method, path, body) {
  let token;
  try {
    token = await accessToken();
  } catch {
    throw new SessionExpired("Your session expired. Please sign in again.");
  }
  const res = await fetch(apiUrl + path, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401) throw new SessionExpired("Your session expired. Please sign in again.");
  if (res.status === 204) return null;
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || data.message || `Request failed (${res.status})`);
    err.status = res.status;
    throw err;
  }
  return data;
}

// --- UI helpers -------------------------------------------------------------

function showMessage(text, kind = "error") {
  const el = $("#message");
  el.textContent = text;
  el.className = `message ${kind}`;
  el.hidden = !text;
}

function fail(err) {
  if (err instanceof SessionExpired) {
    clearSession();
    showAuth("sign-in-form");
  }
  showMessage(err.message);
}

let pendingEmail = "";
let pendingPassword = ""; // kept in memory only, to sign in right after confirming

function setPendingEmail(email) {
  pendingEmail = email;
  document.querySelectorAll("[data-pending-email]").forEach((el) => (el.textContent = email));
}

function showForm(viewId, formId) {
  for (const view of ["#auth-view", "#vault-view", "#todo-view"]) $(view).hidden = view !== viewId;
  $("#user-box").hidden = viewId === "#auth-view";
  for (const form of $(viewId).querySelectorAll("form")) form.hidden = formId ? form.id !== formId : false;
  $(`${viewId} form:not([hidden]) input`)?.focus();
}

const showAuth = (formId) => showForm("#auth-view", formId);
const showVault = (formId) => showForm("#vault-view", formId);

// Wire a form: disable its button while the async handler runs, show errors.
function onSubmit(form, handler) {
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    showMessage("");
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      await handler(new FormData(form));
    } catch (err) {
      fail(err);
    } finally {
      button.disabled = false;
    }
  });
}

// --- Auth flows -------------------------------------------------------------

onSubmit($("#sign-in-form"), async (data) => {
  const email = data.get("email").trim();
  const password = data.get("password");
  try {
    await signIn(email, password);
  } catch (err) {
    if (err.code !== "UserNotConfirmedException") throw err;
    setPendingEmail(email);
    pendingPassword = password;
    await cognito("ResendConfirmationCode", { ClientId: userPoolClientId, Username: email });
    showAuth("confirm-form");
    showMessage("Your email isn't verified yet. We sent you a new code.", "info");
    return;
  }
  $("#sign-in-form").reset();
  await enterApp();
});

onSubmit($("#sign-up-form"), async (data) => {
  const email = data.get("email").trim();
  const password = data.get("password");
  await cognito("SignUp", {
    ClientId: userPoolClientId,
    Username: email,
    Password: password,
    UserAttributes: [{ Name: "email", Value: email }],
  });
  setPendingEmail(email);
  pendingPassword = password;
  $("#sign-up-form").reset();
  showAuth("confirm-form");
});

onSubmit($("#confirm-form"), async (data) => {
  await cognito("ConfirmSignUp", {
    ClientId: userPoolClientId,
    Username: pendingEmail,
    ConfirmationCode: data.get("code").trim(),
  });
  $("#confirm-form").reset();
  if (pendingPassword) {
    await signIn(pendingEmail, pendingPassword);
    pendingPassword = "";
    await enterApp();
  } else {
    showAuth("sign-in-form");
    showMessage("Email verified. You can sign in now.", "info");
  }
});

$("#resend-code").addEventListener("click", async () => {
  try {
    await cognito("ResendConfirmationCode", { ClientId: userPoolClientId, Username: pendingEmail });
    showMessage("We sent you a new code.", "info");
  } catch (err) {
    fail(err);
  }
});

onSubmit($("#forgot-form"), async (data) => {
  const email = data.get("email").trim();
  await cognito("ForgotPassword", { ClientId: userPoolClientId, Username: email });
  setPendingEmail(email);
  $("#forgot-form").reset();
  showAuth("reset-form");
});

onSubmit($("#reset-form"), async (data) => {
  await cognito("ConfirmForgotPassword", {
    ClientId: userPoolClientId,
    Username: pendingEmail,
    ConfirmationCode: data.get("code").trim(),
    Password: data.get("password"),
  });
  $("#reset-form").reset();
  showAuth("sign-in-form");
  // Todos stay readable: they're locked by the encryption passphrase, not the sign-in password
  showMessage("Password changed. You can sign in now.", "info");
});

for (const link of document.querySelectorAll("[data-show]")) {
  link.addEventListener("click", () => {
    showMessage("");
    showAuth(link.dataset.show);
  });
}

$("#sign-out").addEventListener("click", async () => {
  // Revoke the refresh token server-side; sign out locally even if that fails
  await cognito("GlobalSignOut", { AccessToken: session.accessToken }).catch(() => {});
  clearSession();
  todos = [];
  showMessage("");
  showAuth("sign-in-form");
});

// --- Encryption vault -------------------------------------------------------

// After sign-in: set up the vault (first time) or unlock it.
async function enterApp() {
  const claims = jwtClaims(session.idToken);
  $("#user-email").textContent = claims.email;
  userId = claims.sub; // bound into every ciphertext; the API uses the same sub
  if (dataKey) return showTodos();
  try {
    vaultRecord = await api("GET", "/vault");
    showVault("unlock-form");
  } catch (err) {
    if (err.status !== 404) throw err;
    vaultRecord = null;
    showVault("create-vault-form");
  }
}

onSubmit($("#create-vault-form"), async (data) => {
  const passphrase = data.get("passphrase");
  if (passphrase.length < 12) throw new Error("Use at least 12 characters.");
  if (passphrase !== data.get("confirm")) throw new Error("The passphrases don't match.");
  const { key, record } = await Vault.create(passphrase);
  try {
    await api("PUT", "/vault", record);
  } catch (err) {
    if (err.status !== 409) throw err;
    // Another device set one up in the meantime: use that one
    $("#create-vault-form").reset();
    await enterApp();
    throw new Error("A passphrase was already set on another device. Unlock with that one.");
  }
  vaultRecord = record;
  dataKey = key;
  $("#create-vault-form").reset();
  await showTodos();
});

onSubmit($("#unlock-form"), async (data) => {
  dataKey = await Vault.unlock(data.get("passphrase"), vaultRecord);
  $("#unlock-form").reset();
  await showTodos();
});

$("#reset-vault").addEventListener("click", async () => {
  const sure = confirm(
    "Reset your encryption passphrase?\n\nWithout the old passphrase your todos can't be decrypted, " +
      "so they will all be permanently deleted.",
  );
  if (!sure) return;
  try {
    await api("DELETE", "/vault");
    vaultRecord = null;
    dataKey = null;
    todos = [];
    showVault("create-vault-form");
    showMessage("All todos deleted. Choose a new passphrase.", "info");
  } catch (err) {
    fail(err);
  }
});

// --- Todos ------------------------------------------------------------------

// Client-side shape: { todoId, createdAt, title, done, unreadable }
let todos = [];
let filter = "all";

async function decryptTodo(item) {
  try {
    const { title, done } = await Vault.decryptTodo(dataKey, userId, item.todoId, item.data);
    return { todoId: item.todoId, createdAt: item.createdAt, title, done, unreadable: false };
  } catch {
    // Tampered with, moved from another todo, or encrypted with a different key
    return { todoId: item.todoId, createdAt: item.createdAt, title: "Unreadable todo", done: false, unreadable: true };
  }
}

const encryptTodo = (todoId, title, done) => Vault.encryptTodo(dataKey, userId, todoId, { title, done });

async function showTodos() {
  showForm("#todo-view");
  todos = await Promise.all((await api("GET", "/todos")).map(decryptTodo));
  render();
  $("#add-form input").focus();
}

function replaceTodo(updated) {
  todos = todos.map((t) => (t.todoId === updated.todoId ? updated : t));
}

function render() {
  const list = $("#todo-list");
  const visible = todos.filter((t) => filter === "all" || (filter === "done") === t.done);
  list.replaceChildren(...visible.map(todoItem));
  if (!visible.length) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = todos.length ? "Nothing here." : "No todos yet. Add one above.";
    list.append(empty);
  }
  const left = todos.filter((t) => !t.done).length;
  $("#count").textContent = `${left} ${left === 1 ? "item" : "items"} left`;
  $("#clear-done").hidden = !todos.some((t) => t.done);
}

function todoItem(todo) {
  const li = document.createElement("li");
  li.className = `todo${todo.done ? " done" : ""}${todo.unreadable ? " unreadable" : ""}`;

  const check = document.createElement("input");
  check.type = "checkbox";
  check.checked = todo.done;
  check.disabled = todo.unreadable;
  check.setAttribute("aria-label", `Mark "${todo.title}" as ${todo.done ? "not done" : "done"}`);
  check.addEventListener("change", async () => {
    check.disabled = true;
    try {
      const data = await encryptTodo(todo.todoId, todo.title, check.checked);
      await api("PATCH", `/todos/${todo.todoId}`, { data });
      replaceTodo({ ...todo, done: check.checked });
      render();
    } catch (err) {
      check.checked = todo.done;
      check.disabled = false;
      fail(err);
    }
  });

  const title = document.createElement("span");
  title.className = "title";
  title.textContent = todo.title;
  if (todo.unreadable) {
    title.title = "This todo couldn't be decrypted with your key. You can delete it.";
  } else {
    title.title = "Double-click to edit";
    title.addEventListener("dblclick", () => startEdit(li, title, todo));
  }

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove";
  remove.textContent = "×";
  remove.setAttribute("aria-label", `Delete "${todo.title}"`);
  remove.addEventListener("click", async () => {
    remove.disabled = true;
    try {
      await api("DELETE", `/todos/${todo.todoId}`);
      todos = todos.filter((t) => t.todoId !== todo.todoId);
      render();
    } catch (err) {
      remove.disabled = false;
      fail(err);
    }
  });

  li.append(check, title, remove);
  return li;
}

function startEdit(li, title, todo) {
  const input = document.createElement("input");
  input.className = "edit";
  input.value = todo.title;
  input.maxLength = 200;
  input.setAttribute("aria-label", "Edit todo");
  li.replaceChild(input, title);
  input.focus();
  input.select();

  let finished = false;
  const finish = async (save) => {
    if (finished) return;
    finished = true;
    const value = input.value.trim();
    if (save && value && value !== todo.title) {
      try {
        const data = await encryptTodo(todo.todoId, value, todo.done);
        await api("PATCH", `/todos/${todo.todoId}`, { data });
        replaceTodo({ ...todo, title: value });
      } catch (err) {
        fail(err);
      }
    }
    render();
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") finish(true);
    if (e.key === "Escape") finish(false);
  });
  input.addEventListener("blur", () => finish(true));
}

onSubmit($("#add-form"), async (data) => {
  const title = data.get("title").trim();
  if (!title) return;
  // The id is chosen here because it's bound into the ciphertext
  const todoId = crypto.randomUUID();
  const created = await api("POST", "/todos", { todoId, data: await encryptTodo(todoId, title, false) });
  todos.push({ todoId, createdAt: created.createdAt, title, done: false, unreadable: false });
  $("#add-form").reset();
  render();
});

for (const button of document.querySelectorAll("[data-filter]")) {
  button.addEventListener("click", () => {
    filter = button.dataset.filter;
    for (const b of document.querySelectorAll("[data-filter]")) {
      b.setAttribute("aria-pressed", String(b === button));
    }
    render();
  });
}

$("#clear-done").addEventListener("click", async () => {
  const done = todos.filter((t) => t.done);
  const results = await Promise.allSettled(done.map((t) => api("DELETE", `/todos/${t.todoId}`)));
  const removed = new Set(done.filter((_, i) => results[i].status === "fulfilled").map((t) => t.todoId));
  todos = todos.filter((t) => !removed.has(t.todoId));
  render();
  const failed = results.find((r) => r.status === "rejected");
  if (failed) fail(failed.reason);
});

// --- Start ------------------------------------------------------------------

if (session) {
  enterApp().catch(fail);
} else {
  showAuth("sign-in-form");
}
