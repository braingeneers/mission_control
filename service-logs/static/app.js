const form = document.querySelector("#filters");
const service = document.querySelector("#service");
const results = document.querySelector("#results");
const entries = document.querySelector("#entries");
const status = document.querySelector("#status");
const searchButton = document.querySelector("#search");
const refresh = document.querySelector("#refresh");
const query = form.elements.q;
const showContext = document.querySelector("#context");
const wrap = document.querySelector("#wrap");
const rowKeys = new WeakMap();
let request;
let displayedQuery;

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

async function searchLogs() {
  request?.abort();
  const current = new AbortController();
  request = current;
  const params = new URLSearchParams(new FormData(form));
  for (const name of ["q", "minutes", "stream"]) {
    if (!params.get(name)) params.delete(name);
  }
  params.set("limit", "1000");
  if (params.has("q") && showContext.checked) params.set("context", "3");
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
service.addEventListener("change", () => form.requestSubmit());
refresh.addEventListener("click", loadServices);
query.addEventListener("input", () => {
  showContext.disabled = !query.value;
  if (showContext.disabled) showContext.checked = false;
});
showContext.addEventListener("change", () => form.requestSubmit());
wrap.addEventListener("change", () => {
  const anchor = scrollAnchor();
  results.classList.toggle("no-wrap", !wrap.checked);
  if (!results.hidden) restoreScroll(anchor);
});

async function loadServices() {
  refresh.disabled = true;
  try {
    const { services } = await getJSON("/api/services");
    if (!services.length) {
      request?.abort();
      request = undefined;
      service.replaceChildren(new Option("No services discovered", ""));
      service.disabled = true;
      searchButton.disabled = true;
      renderRows([]);
      showStatus("No services discovered yet. Try Refresh shortly.");
      return;
    }
    const previous = service.value;
    service.replaceChildren(...services.map(item => new Option(item.name, item.name)));
    if (services.some(item => item.name === previous)) service.value = previous;
    service.disabled = false;
    searchButton.disabled = false;
    form.requestSubmit();
  } catch (error) {
    request?.abort();
    request = undefined;
    renderRows([]);
    showStatus(error.message, "warning");
  } finally {
    refresh.disabled = false;
  }
}

loadServices();
