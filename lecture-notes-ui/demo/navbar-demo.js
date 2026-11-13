/* =====================================================================================================
   What this file does:
     A tiny stand-alone page to try the bottom navbar on its own.

   How it fits:
     Open /demo/navbar-demo.html. Not used by the real app.

   Start reading at:
     This is the whole file.
   ===================================================================================================== */

(function () {
  "use strict";
  var out = document.getElementById("nb-demo-out");
  AQ.navbar.mount(document.getElementById("nb-demo-mount"), {
    items: AQ.navbar.DEFAULT_ITEMS,
    active: "dashboard",
    onSelect: function (id) { out.textContent = "Active: " + id; }
  });
})();
