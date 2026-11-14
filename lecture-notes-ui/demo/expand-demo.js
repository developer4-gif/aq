/* =====================================================================================================
   What this file does:
     Builds the expand demo page: the compact streak card + 3 dummy cards, all expandable.

   How it fits:
     Stand-alone test page for AQ.expand, AQ.motion and AQ.streakView (no app.js, no store).
     ?open=streak (or ?open=1 / 2 / 3) opens that card's panel on load, for headless screenshots.

   Start reading at:
     section 2, the setup at the bottom.
   ===================================================================================================== */
(function () {
  "use strict";
  var el = AQ.util.el;

  // ===== 1. A dummy card with a bar "chart" in its full view =====
  function dummyCard(title, value, accent, seed) {
    var card = el("section", "xd__card");
    card.style.setProperty("--card-accent", accent);
    card.appendChild(el("p", "dash__tag", "Demo card"));
    card.appendChild(el("h2", null, title));
    var num = el("p", "xd__num", "0"); card.appendChild(num);
    AQ.expand.attach(card, {
      title: title,
      renderFull: function (c) {
        var box = el("div", "xd__full");
        box.appendChild(el("p", "muted", "Full view of \"" + title + "\". Esc, the backdrop or x closes it."));
        var bars = el("div", "xd__bars");
        for (var i = 0; i < 24; i++) { var b = el("i"); b.style.height = (20 + ((i * seed * 37) % 80)) + "%"; bars.appendChild(b); }
        box.appendChild(bars);
        c.appendChild(box);
        return { destroy: function () { box.remove(); } };
      }
    });
    AQ.motion.spotlight(card);
    AQ.motion.tilt(card, { max: 4 });
    return { node: card, num: num, value: value };
  }

  // ===== 2. Setup =====
  // (no sample streak: the card shows this browser's real streak, or its empty state)
  var grid = document.getElementById("xd-grid");
  AQ.motion.aurora(grid);
  var slot = el("div", "xd__slot"); grid.appendChild(slot);
  var streak = AQ.streakView.mount(slot, { mode: "compact" });
  var cards = [dummyCard("Time studied", 412, "#7ea8ff", 3), dummyCard("Courses", 64, "#9be7b0", 5), dummyCard("Notes", 23, "#f0a06a", 7)];
  cards.forEach(function (c) { grid.appendChild(c.node); AQ.motion.countUp(c.num, c.value, { duration: 1200 }); });
  AQ.motion.reveal(grid, { selector: ".xd__card, .xd__slot" });

  var m = /[?&]open=(\w+)/.exec(location.search);
  if (m) setTimeout(function () {
    if (m[1] === "streak") streak.open();
    else if (cards[+m[1] - 1]) cards[+m[1] - 1].node.click();
  }, 300);
})();
