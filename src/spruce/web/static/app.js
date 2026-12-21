(function () {
  var menu = document.getElementById("menu");
  if (menu) {
    menu.addEventListener("click", function () {
      var nav = document.getElementById("nav");
      if (nav) nav.classList.toggle("open");
    });
  }
  document.addEventListener("play", function (event) {
    var playing = event.target;
    if (!(playing instanceof HTMLVideoElement)) return;
    document.querySelectorAll("video").forEach(function (video) {
      if (video !== playing && !video.paused) video.pause();
    });
  }, true);
  document.addEventListener("error", function (event) {
    var video = event.target;
    if (!(video instanceof HTMLVideoElement) || !video.classList.contains("inline-video")) return;
    video.hidden = true;
    var badge = video.nextElementSibling;
    if (badge) badge.hidden = false;
  }, true);
  var busy = false;
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (busy) {
      event.preventDefault();
      return;
    }
    busy = true;
    var submitter = event.submitter;
    if (submitter && submitter.name) {
      var carried = document.createElement("input");
      carried.type = "hidden";
      carried.name = submitter.name;
      carried.value = submitter.value;
      form.appendChild(carried);
    }
    form.querySelectorAll("button").forEach(function (button) {
      button.disabled = true;
      if ((button.textContent || "") === "Spruce it up") button.textContent = "Sprucing";
    });
  });

  var panel = document.getElementById("progress");
  if (!panel) return;
  var timer = null;

  function paint(data) {
    if (!data || !data.running) {
      if (data && data.error) {
        panel.hidden = false;
        panel.dataset.running = "0";
        panel.querySelector("[data-stage]").textContent = data.stage || "Scan stopped";
        panel.querySelector("[data-current]").textContent = data.error;
        return;
      }
      if (panel.dataset.running === "1") window.location.reload();
      panel.hidden = true;
      panel.dataset.running = "0";
      return;
    }
    panel.hidden = false;
    panel.dataset.running = "1";
    panel.querySelector("[data-stage]").textContent = data.stage || "Working";
    panel.querySelector("[data-current]").textContent = data.current || "";
    panel.querySelector("[data-count]").textContent = (data.done || 0) + " / " + (data.total || 0);
    panel.querySelector("[data-elapsed]").textContent = data.elapsed || "";
    var bar = panel.querySelector("[data-bar]");
    if (bar) bar.value = data.percent || 0;
  }

  function poll() {
    fetch("/progress", { headers: { Accept: "application/json" } })
      .then(function (response) { return response.json(); })
      .then(paint)
      .catch(function () {});
  }

  poll();
  timer = window.setInterval(poll, 1000);
})();
