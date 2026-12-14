"use strict";
// Confirm dialogs: links marked data-dialog load into <dialog>; without JS they open as pages.
const dialog = document.getElementById("dialog");

document.addEventListener("click", (event) => {
  const opener = event.target.closest("[data-dialog]");
  if (opener && !event.metaKey && !event.ctrlKey) {
    event.preventDefault();
    htmx.ajax("GET", opener.href, { target: "#dialog-body", swap: "innerHTML" });
    return;
  }
  if (event.target === dialog || (dialog.open && event.target.closest("[data-close]"))) {
    event.preventDefault();
    dialog.close();
    return;
  }
  if (event.target.closest("[data-print]")) window.print();
  if (event.target.closest("[data-add-price]")) {
    const count = document.getElementById("id_prices-TOTAL_FORMS");
    const html = document.getElementById("price-template").innerHTML.replaceAll("__prefix__", count.value);
    document.getElementById("price-rows").insertAdjacentHTML("beforeend", html);
    count.value = Number(count.value) + 1;
  }
  // Small screens: More opens the menu from the side.
  if (event.target.closest("[data-toggle-side]")) showSide(true);
  else if (event.target.closest("[data-close-side]")) showSide(false);
  // Only one drop-down menu at a time, and none after a click elsewhere.
  for (const menu of document.querySelectorAll("details.menu[open]")) {
    if (!menu.contains(event.target)) menu.open = false;
  }
});
const side = document.getElementById("side");
const toggle = document.querySelector("[data-toggle-side]");
function showSide(open) {
  if (side.classList.contains("side-open") === open) return;
  side.classList.toggle("side-open", open);
  toggle.setAttribute("aria-expanded", String(open));
  if (open) side.querySelector("[data-close-side]").focus();
  else toggle.focus();
}
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  showSide(false);
  const menu = document.querySelector("details.menu[open]");
  if (menu) {
    menu.open = false;
    menu.querySelector("summary").focus();
  }
});
// On a phone each table row becomes a card, so every cell needs its column's name.
function nameCells(root) {
  for (const table of root.querySelectorAll("table.table:not(.table-fixed-rows)")) {
    const heads = [...table.querySelectorAll("thead th")].map((th) => th.textContent.trim());
    if (!heads.length) continue;
    table.classList.add("table-cards");
    for (const row of table.querySelectorAll("tbody tr, tfoot tr")) {
      let column = 0;
      for (const cell of row.cells) {
        cell.dataset.label = heads[column] || "";
        column += cell.colSpan;
      }
    }
  }
}
nameCells(document);

document.addEventListener("htmx:afterSwap", (event) => {
  if (event.detail.target.id === "dialog-body" && !dialog.open) dialog.showModal();
  nameCells(event.detail.target);
  // Keep "Export CSV" in step with the filters currently applied.
  const exportLink = document.getElementById("export");
  if (event.detail.target.id === "results" && exportLink) {
    const params = new URL(event.detail.pathInfo.responsePath || event.detail.pathInfo.finalRequestPath, location).searchParams;
    params.delete("page");
    params.set("export", "csv");
    exportLink.href = "?" + params;
  }
});

// A signed-out or failed HTMX request should never look like "nothing happened".
document.addEventListener("htmx:responseError", () => {
  document.getElementById("messages").innerHTML =
    '<div class="alert alert-bad">That did not work. Reload the page and try again.</div>';
});

// One click, one submission.
document.addEventListener("submit", (event) => {
  const button = event.target.method === "post" && event.target.querySelector("button:not([type=button])");
  if (button) setTimeout(() => (button.disabled = true));
});
document.addEventListener("htmx:afterRequest", () => {
  document.querySelectorAll("button:disabled").forEach((b) => (b.disabled = false));
});
