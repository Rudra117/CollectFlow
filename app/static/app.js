/* CollectFlow minimal vanilla JS helpers (copy, toasts, modal confirm, live poll) */
(function () {
  window.cfToast = function (message, variant) {
    var host = document.getElementById("cf-toasts");
    if (!host) return;
    var el = document.createElement("div");
    el.className = "toast" + (variant === "accent" ? " toast-accent" : "");
    el.setAttribute("role", "status");
    el.textContent = message;
    host.appendChild(el);
    setTimeout(function () {
      if (el.parentNode) el.parentNode.removeChild(el);
    }, 4500);
  };

  window.cfCopy = function (text, button) {
    if (!navigator.clipboard) return;
    navigator.clipboard.writeText(text).then(function () {
      if (button) {
        var prev = button.textContent;
        button.textContent = "Copied";
        setTimeout(function () { button.textContent = prev; }, 1600);
      }
      window.cfToast("Copied to clipboard");
    });
  };

  window.cfOpenModal = function (id) {
    var dlg = document.getElementById(id);
    if (dlg && typeof dlg.showModal === "function") dlg.showModal();
  };

  window.cfCloseModal = function (id) {
    var dlg = document.getElementById(id);
    if (dlg && typeof dlg.close === "function") dlg.close();
  };

  window.__cfKnownInvoices = null;

  function initKnownInvoices() {
    var live = document.getElementById("dashboard-live");
    if (!live) return;
    var rows = live.querySelectorAll("tr[data-invoice-number]");
    window.__cfKnownInvoices = new Set();
    rows.forEach(function (row) {
      window.__cfKnownInvoices.add(row.getAttribute("data-invoice-number"));
    });
  }

  document.addEventListener("DOMContentLoaded", initKnownInvoices);

  document.body.addEventListener("cfToast", function (evt) {
    if (evt.detail && evt.detail.message) {
      window.cfToast(evt.detail.message, evt.detail.variant || "");
    }
  });

  document.addEventListener("htmx:afterSwap", function (evt) {
    var target = evt.detail && evt.detail.target;
    if (!target || target.id !== "dashboard-live") return;

    var rows = target.querySelectorAll("tr[data-invoice-number]");
    var current = new Set();
    var known = window.__cfKnownInvoices;
    var newlyCreated = [];

    rows.forEach(function (row) {
      var num = row.getAttribute("data-invoice-number");
      var via = row.getAttribute("data-created-via");
      current.add(num);
      if (known !== null && !known.has(num)) {
        newlyCreated.push({ num: num, via: via, row: row });
      }
    });

    newlyCreated.forEach(function (item) {
      item.row.classList.add("row-highlight");
      var prefix = item.via === "claude" ? "Claude just created " : "New invoice ";
      window.cfToast(prefix + item.num, "accent");
    });

    window.__cfKnownInvoices = current;
  });
})();
