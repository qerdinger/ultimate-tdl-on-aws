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
  if (!res.ok) throw new Error(data.error || data.message || `Request failed (${res.status})`);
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

function showAuth(formId) {
  $("#todo-view").hidden = true;
  $("#user-box").hidden = true;
  $("#auth-view").hidden = false;
  for (const form of $("#auth-view").querySelectorAll("form")) form.hidden = form.id !== formId;
  $(`#${formId} input`)?.focus();
}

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

// --- Todos ------------------------------------------------------------------

let todos = [];
let filter = "all";

async function enterApp() {
  $("#auth-view").hidden = true;
  $("#todo-view").hidden = false;
  $("#user-box").hidden = false;
  $("#user-email").textContent = jwtClaims(session.idToken).email;
  todos = await api("GET", "/todos");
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
  li.className = todo.done ? "todo done" : "todo";

  const check = document.createElement("input");
  check.type = "checkbox";
  check.checked = todo.done;
  check.setAttribute("aria-label", `Mark "${todo.title}" as ${todo.done ? "not done" : "done"}`);
  check.addEventListener("change", async () => {
    check.disabled = true;
    try {
      replaceTodo(await api("PATCH", `/todos/${todo.todoId}`, { done: check.checked }));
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
  title.title = "Double-click to edit";
  title.addEventListener("dblclick", () => startEdit(li, title, todo));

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
        replaceTodo(await api("PATCH", `/todos/${todo.todoId}`, { title: value }));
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
  const created = await api("POST", "/todos", { title: data.get("title").trim() });
  todos.push(created);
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
