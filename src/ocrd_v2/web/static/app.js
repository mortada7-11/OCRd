"use strict";

// Renew the progress of an unfinished job, then load its results.
async function follow(section) {
  let wait = 2000;
  try {
    const response = await fetch(section.dataset.follow, {
      headers: { "X-Requested-With": "fetch" },
    });
    if (response.status === 401 || response.status === 404) {
      location.reload(); // leads to the login page, or says that the job is gone
      return;
    }
    if (response.ok) {
      const renewed = new DOMParser().parseFromString(await response.text(), "text/html");
      const next = renewed.querySelector("section");
      if (!("follow" in next.dataset)) {
        location.reload();
        return;
      }
      section.replaceWith(next);
      section = next;
    } else {
      wait = Math.max(10, Number(response.headers.get("Retry-After")) || 0) * 1000;
    }
  } catch {
    wait = 10000; // the web UI cannot be reached
  }
  setTimeout(() => whenVisible(() => follow(section)), wait);
}

// Pages in the background do not use up the API key's request rate.
function whenVisible(action) {
  if (!document.hidden) {
    action();
    return;
  }
  document.addEventListener("visibilitychange", () => whenVisible(action), { once: true });
}

for (const section of document.querySelectorAll("[data-follow]")) {
  setTimeout(() => whenVisible(() => follow(section)), 1000);
}

for (const input of document.querySelectorAll("[data-max-bytes]")) {
  input.addEventListener("change", () => {
    const file = input.files[0];
    const tooLarge = file && file.size > Number(input.dataset.maxBytes);
    input.setCustomValidity(tooLarge ? "This file is larger than the limit." : "");
    input.reportValidity();
  });
}

document.addEventListener("submit", (event) => {
  const { confirm: question, busy } = event.target.dataset;
  if (question && !confirm(question)) {
    event.preventDefault();
    return;
  }
  if (busy) {
    const button = event.target.querySelector("button");
    button.disabled = true;
    button.dataset.label = button.textContent;
    button.textContent = busy;
  }
});

// A page restored by the back button must not stay busy.
window.addEventListener("pageshow", () => {
  for (const button of document.querySelectorAll("button[data-label]")) {
    button.disabled = false;
    button.textContent = button.dataset.label;
  }
});

for (const input of document.querySelectorAll("[data-select]")) {
  input.addEventListener("focus", () => input.select());
}

if (!window.isSecureContext) {
  for (const notice of document.querySelectorAll("[data-insecure-only]")) {
    notice.hidden = false;
  }
}
