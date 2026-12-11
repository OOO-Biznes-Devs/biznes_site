// CRM: подтверждения действий и кнопки −/+ «До відвантаження».
document.addEventListener("submit", (e) => {
  const form = e.target.closest("form");
  const btn = e.submitter;
  const msg = (btn && btn.dataset.confirm) || (form && form.dataset.confirm);
  if (msg && !window.confirm(msg)) e.preventDefault();
});
document.addEventListener("click", (e) => {
  const b = e.target.closest(".stepper button[data-step]");
  if (!b) return;
  const input = b.parentElement.querySelector("input");
  const min = Number(input.min || 0), max = Number(input.max || 9999);
  input.value = Math.min(max, Math.max(min, Number(input.value || 0) + Number(b.dataset.step)));
});
