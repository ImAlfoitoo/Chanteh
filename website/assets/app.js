/**
 * Chanteh (@ChantehTools_bot) — Lightweight Zero-Dependency Interactions
 * Powers: 19-tool category filtering, Persian instant search, mobile drawer,
 * accessible FAQ accordion, copy-handle toast, and scroll reveal.
 */
(function () {
  "use strict";

  function normalizeFa(text) {
    if (!text) return "";
    return String(text)
      .toLowerCase()
      .replace(/ي/g, "ی")
      .replace(/ك/g, "ک")
      .replace(/[\u200c\u064b-\u065f\u0670]/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function toPersianDigits(num) {
    return String(num).replace(/\d/g, function (d) {
      return "۰۱۲۳۴۵۶۷۸۹"[Number(d)];
    });
  }

  /* ------------------------------------------------------------------
     1. Toast Feedback & Copy @ChantehTools_bot
     ------------------------------------------------------------------ */
  var toastEl = document.getElementById("chanteh-toast");
  var toastTimer = null;

  function showToast(message) {
    if (!toastEl) return;
    toastEl.textContent = message;
    toastEl.classList.add("is-visible");
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () {
      toastEl.classList.remove("is-visible");
    }, 2600);
  }

  function copyText(value) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(value);
    }
    return new Promise(function (resolve, reject) {
      try {
        var area = document.createElement("textarea");
        area.value = value;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        document.execCommand("copy");
        document.body.removeChild(area);
        resolve();
      } catch (err) {
        reject(err);
      }
    });
  }

  document.querySelectorAll("[data-copy-handle]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var handle = btn.getAttribute("data-copy-handle") || "@ChantehTools_bot";
      copyText(handle)
        .then(function () {
          showToast("آیدی " + handle + " در کلیپ‌بورد کپی شد.");
        })
        .catch(function () {
          showToast("آیدی ربات: " + handle);
        });
    });
  });

  /* ------------------------------------------------------------------
     2. Mobile Navigation Drawer
     ------------------------------------------------------------------ */
  var menuToggle = document.querySelector("[data-menu-toggle]");
  var mobileDrawer = document.getElementById("mobile-drawer");

  function closeDrawer() {
    if (!menuToggle || !mobileDrawer) return;
    mobileDrawer.classList.remove("is-open");
    menuToggle.setAttribute("aria-expanded", "false");
  }

  if (menuToggle && mobileDrawer) {
    menuToggle.addEventListener("click", function () {
      var isOpen = mobileDrawer.classList.toggle("is-open");
      menuToggle.setAttribute("aria-expanded", isOpen ? "true" : "false");
    });

    mobileDrawer.querySelectorAll("a").forEach(function (link) {
      link.addEventListener("click", closeDrawer);
    });

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") closeDrawer();
    });

    document.addEventListener("click", function (e) {
      if (
        mobileDrawer.classList.contains("is-open") &&
        !mobileDrawer.contains(e.target) &&
        !menuToggle.contains(e.target)
      ) {
        closeDrawer();
      }
    });
  }

  /* ------------------------------------------------------------------
     3. 19 Capabilities Interactive Filter Tabs & Instant Persian Search
     ------------------------------------------------------------------ */
  var filterTabs = Array.prototype.slice.call(document.querySelectorAll("[data-filter]"));
  var toolCards = Array.prototype.slice.call(document.querySelectorAll("[data-tool-card]"));
  var searchInput = document.getElementById("tools-search");
  var resultsCount = document.getElementById("tools-count");
  var emptyState = document.getElementById("tools-empty");
  var resetBtn = document.getElementById("tools-reset");

  if (toolCards.length > 0) {
    var activeCategory = "all";
    var totalCount = toolCards.length;

    // Precompute normalized searchable text for instant filtering
    var indexedCards = toolCards.map(function (card) {
      return {
        el: card,
        category: card.getAttribute("data-category") || "all",
        haystack: normalizeFa(
          (card.getAttribute("data-keywords") || "") + " " + (card.textContent || "")
        )
      };
    });

    function applyFilter() {
      var query = normalizeFa(searchInput ? searchInput.value : "");
      var visible = 0;

      indexedCards.forEach(function (item) {
        var matchesCat = activeCategory === "all" || item.category === activeCategory;
        var matchesQuery = !query || item.haystack.indexOf(query) !== -1;
        var show = matchesCat && matchesQuery;
        item.el.classList.toggle("is-hidden", !show);
        if (show) visible += 1;
      });

      if (resultsCount) {
        resultsCount.textContent =
          "نمایش " + toPersianDigits(visible) + " از " + toPersianDigits(totalCount) + " قابلیت فعال";
      }

      if (emptyState) {
        emptyState.classList.toggle("is-visible", visible === 0);
      }
    }

    filterTabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        activeCategory = tab.getAttribute("data-filter") || "all";
        filterTabs.forEach(function (t) {
          var selected = t === tab;
          t.classList.toggle("is-active", selected);
          t.setAttribute("aria-pressed", selected ? "true" : "false");
        });
        applyFilter();
      });
    });

    if (searchInput) {
      searchInput.addEventListener("input", applyFilter);
    }

    if (resetBtn) {
      resetBtn.addEventListener("click", function () {
        activeCategory = "all";
        if (searchInput) searchInput.value = "";
        filterTabs.forEach(function (t) {
          var isAll = t.getAttribute("data-filter") === "all";
          t.classList.toggle("is-active", isAll);
          t.setAttribute("aria-pressed", isAll ? "true" : "false");
        });
        applyFilter();
        if (searchInput) searchInput.focus();
      });
    }

    applyFilter();
  }

  /* ------------------------------------------------------------------
     4. Accessible FAQ Accordion
     ------------------------------------------------------------------ */
  var faqTriggers = Array.prototype.slice.call(document.querySelectorAll(".faq-trigger"));

  faqTriggers.forEach(function (trigger) {
    trigger.addEventListener("click", function () {
      var expanded = trigger.getAttribute("aria-expanded") === "true";
      var panelId = trigger.getAttribute("aria-controls");
      var panel = panelId ? document.getElementById(panelId) : null;

      // Close sibling items for clean reading
      faqTriggers.forEach(function (other) {
        if (other !== trigger) {
          other.setAttribute("aria-expanded", "false");
          var otherId = other.getAttribute("aria-controls");
          var otherPanel = otherId ? document.getElementById(otherId) : null;
          if (otherPanel) otherPanel.hidden = true;
        }
      });

      trigger.setAttribute("aria-expanded", expanded ? "false" : "true");
      if (panel) panel.hidden = expanded;
    });
  });

  /* ------------------------------------------------------------------
     5. Subtle Scroll-Reveal (Respects prefers-reduced-motion)
     ------------------------------------------------------------------ */
  var revealItems = document.querySelectorAll(".reveal");
  var prefersReduced =
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  if (revealItems.length > 0) {
    if (prefersReduced || !("IntersectionObserver" in window)) {
      revealItems.forEach(function (el) {
        el.classList.add("is-visible");
      });
    } else {
      var observer = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (entry) {
            if (entry.isIntersecting) {
              entry.target.classList.add("is-visible");
              observer.unobserve(entry.target);
            }
          });
        },
        { threshold: 0.08, rootMargin: "0px 0px -30px 0px" }
      );

      revealItems.forEach(function (el) {
        observer.observe(el);
      });
    }
  }
})();
