"use strict";

(() => {
  const button = document.getElementById("copy-patient-message");
  const message = document.getElementById("patient-message");
  const answer = document.getElementById("copy-answer");
  if (!button || !message || !answer || !navigator.clipboard?.writeText) return;
  document.getElementById("copy-control").hidden = false;
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(message.textContent);
      answer.textContent = button.dataset.copied;
    } catch {
      message.focus();
      window.getSelection()?.selectAllChildren(message);
      answer.textContent = button.dataset.failed;
    }
  });
})();
