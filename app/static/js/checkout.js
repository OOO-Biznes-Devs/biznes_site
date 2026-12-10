// Автодополнение города и отделения Новой Почты (без зависимостей).
(function () {
  "use strict";

  function debounce(fn, ms) {
    var t;
    return function () {
      var args = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, args); }, ms);
    };
  }

  var status = document.getElementById("np-status");

  function setup(opts) {
    var input = document.getElementById(opts.input);
    var hidden = document.getElementById(opts.hidden);
    var list = document.getElementById(opts.list);
    var items = [], active = -1, controller = null;

    function close() {
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      active = -1;
    }

    function render() {
      list.innerHTML = "";
      items.forEach(function (it, i) {
        var li = document.createElement("li");
        li.setAttribute("role", "option");
        li.setAttribute("aria-selected", i === active ? "true" : "false");
        li.textContent = opts.label(it);
        li.addEventListener("mousedown", function (e) { e.preventDefault(); choose(i); });
        list.appendChild(li);
      });
      list.hidden = items.length === 0;
      input.setAttribute("aria-expanded", items.length ? "true" : "false");
    }

    function choose(i) {
      var it = items[i];
      if (!it) return;
      input.value = opts.label(it);
      hidden.value = it.ref;
      close();
      if (opts.onChoose) opts.onChoose(it);
    }

    var load = debounce(function () {
      var url = opts.url(input.value.trim());
      if (!url) { items = []; render(); return; }
      if (controller) controller.abort();
      controller = new AbortController();
      fetch(url, { signal: controller.signal, headers: { Accept: "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          status.textContent = data.error || "";
          items = data.items || [];
          active = -1;
          render();
        })
        .catch(function (e) { if (e.name !== "AbortError") status.textContent = "Не вдалося завантажити дані Нової Пошти"; });
    }, 250);

    input.addEventListener("input", function () {
      hidden.value = "";
      if (opts.onReset) opts.onReset();
      load();
    });
    input.addEventListener("focus", function () { if (opts.loadOnFocus) load(); });
    input.addEventListener("blur", function () { setTimeout(close, 100); });
    input.addEventListener("keydown", function (e) {
      if (list.hidden) return;
      if (e.key === "ArrowDown") { active = Math.min(active + 1, items.length - 1); render(); e.preventDefault(); }
      else if (e.key === "ArrowUp") { active = Math.max(active - 1, 0); render(); e.preventDefault(); }
      else if (e.key === "Enter" && active >= 0) { choose(active); e.preventDefault(); }
      else if (e.key === "Escape") { close(); }
    });
    return { input: input, hidden: hidden, load: load };
  }

  var wh = setup({
    input: "np-wh", hidden: "np-wh-ref", list: "np-wh-list", loadOnFocus: true,
    url: function (q) {
      var city = document.getElementById("np-city-ref").value;
      return city ? "/api/np/warehouses?city_ref=" + encodeURIComponent(city) + "&q=" + encodeURIComponent(q) : null;
    },
    label: function (w) { return w.name; }
  });

  setup({
    input: "np-city", hidden: "np-city-ref", list: "np-city-list",
    url: function (q) { return q.length >= 2 ? "/api/np/cities?q=" + encodeURIComponent(q) : null; },
    label: function (c) { return c.name; },
    onChoose: function () { wh.input.disabled = false; wh.input.value = ""; wh.hidden.value = ""; wh.input.focus(); },
    onReset: function () { wh.input.disabled = true; wh.input.value = ""; wh.hidden.value = ""; }
  });

  document.getElementById("checkout").addEventListener("submit", function (e) {
    if (!document.getElementById("np-city-ref").value || !wh.hidden.value) {
      status.textContent = "Оберіть місто та відділення зі списку";
      e.preventDefault();
    }
  });
})();
