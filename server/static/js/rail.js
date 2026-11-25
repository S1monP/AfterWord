/* Runs in <head>, before the first paint: a sidebar the user pinned open
   stays open, without a flash of the collapsed rail. */
try { if (localStorage.getItem("aw-rail") === "open") document.documentElement.dataset.rail = "open"; } catch (e) {}
