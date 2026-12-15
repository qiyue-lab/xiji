document.addEventListener("click", event => {
  const dismiss = event.target.closest("[data-dismiss]");
  if (dismiss) dismiss.parentElement.remove();
});

document.addEventListener("submit", event => {
  const form = event.target;
  const message = form.dataset.confirm;
  if (message && !window.confirm(message)) event.preventDefault();
});

document.querySelectorAll("input[type=file]").forEach(input => {
  input.addEventListener("change", () => {
    const label = input.parentElement.querySelector("[data-file-name]");
    if (label) label.textContent = input.files.length ? input.files[0].name : "尚未选择文件";
  });
});

if ("serviceWorker" in navigator && (location.protocol === "https:" || ["localhost", "127.0.0.1"].includes(location.hostname))) {
  window.addEventListener("load", () => navigator.serviceWorker.register("/sw.js").catch(() => {}));
}

const quoteAutorefresh = document.querySelector("[data-quote-autorefresh][data-active='1']");
if (quoteAutorefresh) {
  window.setInterval(() => {
    const editing = document.querySelector("details[open]");
    if (document.visibilityState === "visible" && !editing) window.location.reload();
  }, 60000);
}
