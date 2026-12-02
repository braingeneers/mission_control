const form = document.querySelector("#filters");
const service = document.querySelector("#service");
const results = document.querySelector("#results");
const entries = document.querySelector("#entries");
const status = document.querySelector("#status");
const searchButton = document.querySelector("#search");
const refresh = document.querySelector("#refresh");
const query = form.elements.q;
const timeWindow = form.elements.minutes;
const stream = form.elements.stream;
const showContext = document.querySelector("#context");
const wrap = document.querySelector("#wrap");
const rowKeys = new WeakMap();
let catalog;
let request;
let displayedQuery;

function readView() {
  const encoded = new URLSearchParams(location.search).get("view");
  if (encoded && /^[A-Za-z0-9_-]{1,4096}$/.test(encoded)) {
    try {
      return new URLSearchParams(atob(encoded.replaceAll("-", "+").replaceAll("_", "/")));
    } catch {
      // A damaged link opens the default view.
    }
  }
  return new URLSearchParams();
}

function saveView(params, replace = false) {
  // A single URL-safe value survives the proxy's nested sign-in return URL.
  const encoded = btoa(params.toString()).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  const url = new URL(location.href);
  url.search = `?view=${encoded}`;
  if (url.search === location.search) return;
  if (replace) history.replaceState(null, "", url);
  else history.pushState(null, "", url);
}

function updateContextControl() {
  showContext.disabled = !query.value;
  if (showContext.disabled) showContext.checked = false;
}

function restoreControls(view) {
  query.value = (view.get("q") || "").slice(0, query.maxLength);
  for (const field of [timeWindow, stream]) {
    field.value = view.get(field.name) || "";
    if (field.selectedIndex < 0) field.value = "";
  }
  showContext.checked = view.get("context") === "3";
  updateContextControl();
  wrap.checked = view.get("wrap") !== "0";
  results.classList.toggle("no-wrap", !wrap.checked);
}

function showStatus(message, tone = "") {
  status.textContent = message;
  status.dataset.tone = tone;
}

async function getJSON(url, signal) {
  const response = await fetch(url, { signal, redirect: "manual", cache: "no-store" });
  if (response.type === "opaqueredirect") {
    throw new Error("Your session expired. Reload the page to sign in.");
  }
  const data = await response.json();
  if (!response.ok && data.error) {
    throw new Error(data.error);
  }
  return data;
}

function scrollAnchor() {
  if (results.hidden || results.scrollHeight - results.clientHeight - results.scrollTop <= 8) {
    return null;
  }
  const top = results.getBoundingClientRect().top;
  const first = Array.from(entries.children).find(
    row => rowKeys.has(row) && row.getBoundingClientRect().bottom > top,
  );
  return {
    key: rowKeys.get(first),
    offset: first ? first.getBoundingClientRect().top - top : 0,
    scrollTop: results.scrollTop,
  };
}

function restoreScroll(anchor) {
  if (!anchor) {
    results.scrollTop = results.scrollHeight;
    return;
  }
  const row = anchor.key && Array.from(entries.children).find(item => rowKeys.get(item) === anchor.key);
  results.scrollTop = row
    ? results.scrollTop + row.getBoundingClientRect().top - results.getBoundingClientRect().top - anchor.offset
    : anchor.scrollTop;
}

function renderMessage(text, highlights) {
  const message = document.createElement("span");
  message.className = "message";
  if (!highlights?.length) {
    message.textContent = text;
    return message;
  }
  const characters = Array.from(text);
  let offset = 0;
  for (const [start, end] of highlights) {
    const mark = document.createElement("mark");
    mark.textContent = characters.slice(start, end).join("");
    message.append(characters.slice(offset, start).join(""), mark);
    offset = end;
  }
  message.append(characters.slice(offset).join(""));
  return message;
}

function renderRows(rows, highlights = [], preserveScroll = false) {
  const anchor = preserveScroll ? scrollAnchor() : null;
  const horizontalScroll = preserveScroll ? results.scrollLeft : 0;
  const showContainer = new Set(rows.map(row => row.container)).size > 1;
  const fragment = document.createDocumentFragment();
  let day;
  for (let index = rows.length - 1; index >= 0; index--) {
    const entry = rows[index];
    const date = entry.timestamp.slice(0, 10);
    if (date !== day) {
      const divider = document.createElement("li");
      divider.className = "log-day";
      divider.textContent = `${date} UTC`;
      fragment.append(divider);
      day = date;
    }
    const row = document.createElement("li");
    row.className = "log-line";
    rowKeys.set(row, JSON.stringify([entry.timestamp, entry.container, entry.stream, entry.message]));
    const time = document.createElement("time");
    time.className = "timestamp";
    time.dateTime = entry.timestamp;
    time.title = entry.timestamp;
    time.textContent = entry.timestamp.slice(11, 23);
    const body = document.createElement("span");
    body.className = "line-body";
    if (entry.stream === "stderr" || showContainer) {
      const meta = document.createElement("span");
      meta.className = "line-meta";
      if (entry.stream === "stderr") {
        const stream = document.createElement("span");
        stream.className = "stream";
        stream.textContent = "stderr";
        meta.append(stream);
      }
      if (showContainer) {
        const container = document.createElement("span");
        container.className = "container";
        container.textContent = entry.container;
        container.title = `Container ${entry.container}`;
        meta.append(container);
      }
      body.append(meta);
    }
    body.append(renderMessage(entry.message, highlights[index]));
    row.append(time, body);
    fragment.append(row);
  }
  entries.replaceChildren(fragment);
  results.hidden = rows.length === 0;
  if (!results.hidden) {
    restoreScroll(anchor);
    results.scrollLeft = horizontalScroll;
  }
}

async function searchLogs({ replace = false } = {}) {
  if (!service.value) return;
  request?.abort();
  const current = new AbortController();
  request = current;
  const view = new URLSearchParams(new FormData(form));
  for (const name of ["q", "minutes", "stream"]) {
    if (!view.get(name)) view.delete(name);
  }
  if (view.has("q") && showContext.checked) view.set("context", "3");
  if (!wrap.checked) view.set("wrap", "0");
  saveView(view, replace);
  if (service.selectedOptions[0].dataset.unavailable) {
    renderRows([]);
    showStatus(`Logs for ${service.value} are unavailable. Try Refresh shortly.`, "warning");
    return;
  }
  const params = new URLSearchParams(view);
  params.delete("wrap");
  params.set("limit", "1000");
  const search = params.toString();
  const preserveScroll = search === displayedQuery;
  showStatus("Loading logs…");
  if (!preserveScroll) renderRows([]);
  try {
    const data = await getJSON(`/api/logs?${search}`, current.signal);
    if (request !== current) return;
    renderRows(data.entries, data.highlights, preserveScroll);
    displayedQuery = search;
    const source = data.service;
    const time = source.collected_at
      ? ` · Snapshot ${new Date(source.collected_at).toISOString().slice(11, 19)} UTC`
      : "";
    if (source.status === "waiting") {
      showStatus("Waiting for a fresh snapshot. Try Refresh shortly.", "warning");
    } else if (source.status === "unavailable") {
      showStatus("Docker could not provide logs for this service." + time, "warning");
    } else if (source.status === "no_container") {
      showStatus("No containers found for this service." + time);
    } else {
      const count = data.matched ? `${data.matched} of ${source.retained_entries} retained entries` : "No matching entries";
      const additional = Math.max(0, data.entries.length - data.matched);
      const context = additional ? ` · ${additional} context ${additional === 1 ? "line" : "lines"}` : "";
      const coverage = source.status === "partial" ? " · Incomplete snapshot" : "";
      showStatus(count + context + time + coverage, source.status === "partial" ? "warning" : "");
    }
  } catch (error) {
    if (request !== current || error.name === "AbortError") return;
    renderRows([]);
    showStatus(error.message, "warning");
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  searchLogs();
});
for (const control of [service, timeWindow, stream, showContext]) {
  control.addEventListener("change", () => form.requestSubmit());
}
refresh.addEventListener("click", () => loadServices());
query.addEventListener("input", updateContextControl);
wrap.addEventListener("change", () => {
  const anchor = scrollAnchor();
  results.classList.toggle("no-wrap", !wrap.checked);
  if (!results.hidden) restoreScroll(anchor);
  const view = readView();
  if (wrap.checked) view.delete("wrap");
  else view.set("wrap", "0");
  saveView(view);
});

function selectService(selected, replace = false) {
  service.replaceChildren(...catalog.map(item => new Option(item.name, item.name)));
  if (selected && !catalog.some(item => item.name === selected)) {
    const missing = new Option(`${selected} (unavailable)`, selected);
    missing.dataset.unavailable = "true";
    service.prepend(missing);
  }
  if (selected) service.value = selected;
  if (!service.options.length) {
    request?.abort();
    request = undefined;
    service.add(new Option("No services discovered", ""));
    service.disabled = true;
    searchButton.disabled = true;
    renderRows([]);
    showStatus("No services discovered yet. Try Refresh shortly.");
    return;
  }
  service.disabled = false;
  searchButton.disabled = false;
  searchLogs({ replace });
}

async function loadServices() {
  refresh.disabled = true;
  try {
    const { services } = await getJSON("/api/services");
    const firstLoad = !catalog;
    catalog = services;
    selectService(service.value || readView().get("service"), firstLoad);
  } catch (error) {
    request?.abort();
    request = undefined;
    renderRows([]);
    showStatus(error.message, "warning");
  } finally {
    refresh.disabled = false;
  }
}

window.addEventListener("popstate", () => {
  const view = readView();
  restoreControls(view);
  if (catalog) selectService(view.get("service"), true);
});

restoreControls(readView());
loadServices();
