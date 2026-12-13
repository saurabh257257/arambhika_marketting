// Live alerts: polls the server and shows a browser notification while the dashboard is open.
(function () {
  let last = Number(localStorage.getItem("lastNote") || 0);
  const bell = document.getElementById("bell-count");
  const btn = document.getElementById("enable-alerts");
  if (btn && "Notification" in window) {
    if (Notification.permission === "granted") btn.hidden = true;
    btn.onclick = () => Notification.requestPermission().then(() => (btn.hidden = Notification.permission === "granted"));
  }
  async function poll() {
    try {
      const r = await fetch("/api/notify?after=" + last, { credentials: "same-origin" });
      if (!r.ok) return;
      const d = await r.json();
      if (bell) { bell.textContent = d.unseen; bell.hidden = !d.unseen; }
      if (last && "Notification" in window && Notification.permission === "granted") {
        d.items.forEach((n) => {
          const note = new Notification("Arambhika: " + n.level, { body: n.text, tag: "n" + n.id });
          note.onclick = () => { window.focus(); if (n.link) location.href = n.link; };
        });
      }
      last = d.last;
      localStorage.setItem("lastNote", String(last));
    } catch (e) { /* offline: try again later */ }
  }
  poll();
  setInterval(poll, 20000);
})();
