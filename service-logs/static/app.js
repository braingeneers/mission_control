const form = document.querySelector("#filters");
const service = document.querySelector("#service");
const results = document.querySelector("#results");
const entries = document.querySelector("#entries");
const status = document.querySelector("#status");
const refresh = document.querySelector("#refresh");
let request;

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

function renderRows(rows) {
  const fragment = document.createDocumentFragment();
  for (const entry of rows) {
    const row = document.createElement("tr");
    for (const field of ["timestamp", "stream", "container", "message"]) {
      const value = entry[field];
      const cell = document.createElement("td");
      cell.className = field;
      cell.textContent = value;
      if (field === "stream") cell.dataset.stream = value;
      row.append(cell);
    }
    fragment.append(row);
  }
  entries.replaceChildren(fragment);
  results.hidden = rows.length === 0;
}

async function searchLogs() {
  request?.abort();
  request = new AbortController();
  const params = new URLSearchParams(new FormData(form));
  for (const name of ["q", "minutes", "stream"]) {
    if (!params.get(name)) params.delete(name);
  }
  params.set("limit", "1000");
  showStatus("Loading logs…");
  renderRows([]);
  try {
    const data = await getJSON(`/api/logs?${params}`, request.signal);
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
      renderRows(data.entries);
      const count = data.matched ? `${data.matched} of ${source.retained_entries} retained entries` : "No matching entries";
      const coverage = source.status === "partial" ? " · Incomplete snapshot" : "";
      showStatus(count + time + coverage, source.status === "partial" ? "warning" : "");
    }
  } catch (error) {
    if (error.name !== "AbortError") showStatus(error.message, "warning");
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  searchLogs();
});
service.addEventListener("change", () => form.requestSubmit());
refresh.addEventListener("click", () => form.requestSubmit());

async function loadServices() {
  try {
    const { services } = await getJSON("/api/services");
    if (!services.length) {
      service.options[0].textContent = "No services configured";
      showStatus("A Mission Control operator needs to enable log collection.");
      return;
    }
    service.replaceChildren(...services.map(item => new Option(item.name, item.name)));
    service.disabled = false;
    document.querySelector("#search").disabled = false;
    refresh.disabled = false;
    form.requestSubmit();
  } catch (error) {
    service.options[0].textContent = "Services unavailable";
    showStatus(error.message, "warning");
  }
}

loadServices();
