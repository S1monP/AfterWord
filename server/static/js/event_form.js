/* The event form: "Repeats weekly" shows the Until date; Delete asks first. */
document.addEventListener("DOMContentLoaded", function () {
  /* "Repeats weekly" shows the Until date. */
  var toggle = document.querySelector("[data-repeat-toggle]");
  if (toggle) {
    var parts = document.querySelectorAll("[data-repeat-until]");
    var until = document.querySelector("[name=repeat_until]");
    toggle.addEventListener("change", function () {
      parts.forEach(function (p) { p.hidden = !toggle.checked; });
      until.required = toggle.checked;
      if (!toggle.checked) until.value = "";
    });
  }
  /* Delete asks first. */
  document.querySelectorAll("[data-delete-event]").forEach(function (del) { del.addEventListener("submit", function (e) {
    if (del.dataset.ok) return;
    e.preventDefault();
    AW.confirm({ title: del.dataset.title || "Delete this event?", name: del.dataset.name, text: del.dataset.text }).then(function (yes) {
      if (yes) { del.dataset.ok = "1"; del.submit(); }
    });
  }); });
});
