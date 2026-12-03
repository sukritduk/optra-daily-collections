// Daily entry form: running total, session caps, zero-session pop-up,
// required attachments, and the "same file uploaded before" warning.
(function () {
  "use strict";
  var form = document.getElementById("entry-form");
  if (!form) return;

  // ---- running total -----------------------------------------------------
  function parseAmount(v) {
    v = (v || "").replace(/[,₹\s]/g, "");
    var n = parseFloat(v);
    return isFinite(n) && n >= 0 ? n : 0;
  }
  function inr(n) {
    var d = n % 1 ? 2 : 0;
    return "₹" + n.toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: 2 });
  }
  function updateTotal() {
    var t = 0;
    form.querySelectorAll("input.amount").forEach(function (i) { t += parseAmount(i.value); });
    document.getElementById("total").textContent = inr(t);
  }
  // A payment screenshot is only required when that payment has money in it.
  // A "busy days only" file (the invoice screenshot) is skipped on a day with
  // no money collected and no sessions.
  function dayIsBusy() {
    var busy = false;
    form.querySelectorAll("input.amount").forEach(function (i) { if (parseAmount(i.value) > 0) busy = true; });
    form.querySelectorAll(".therapist input.count").forEach(function (i) { if (parseInt(i.value, 10) > 0) busy = true; });
    form.querySelectorAll(".therapist[data-sessions]").forEach(function (r) { if (parseInt(r.dataset.sessions, 10) > 0) busy = true; });
    return busy;
  }
  function attachmentNeeded(box) {
    if (box.dataset.busy && !dayIsBusy()) return false;
    var m = box.dataset.method;
    if (!m) return true;
    var amt = form.querySelector('input[name="' + m + '"]');
    return !amt || parseAmount(amt.value) > 0;
  }
  function refreshAttachments() {
    form.querySelectorAll(".attach[data-method], .attach[data-busy]").forEach(function (box) {
      var need = attachmentNeeded(box);
      box.classList.toggle("optional", !need);
      var star = box.querySelector(".req-mark"), note = box.querySelector(".not-needed");
      if (star) star.hidden = !need;
      if (note) note.hidden = need;
    });
  }
  form.addEventListener("input", function (e) {
    if (e.target.classList.contains("amount")) { updateTotal(); refreshAttachments(); }
    if (e.target.classList.contains("count") || e.target.classList.contains("half")) { refreshRow(e.target.closest(".therapist")); refreshAttachments(); }
  });
  updateTotal();
  refreshAttachments();

  // ---- therapist rows ----------------------------------------------------
  function rowTotal(row) {
    var t = 0;
    row.querySelectorAll("input.count").forEach(function (i) {
      var n = parseInt(i.value, 10);
      if (n > 0) t += n;
    });
    return t;
  }
  function refreshRow(row) {
    if (!row) return;
    var line = row.querySelector(".status-line");
    var sel = row.querySelector("select.status");
    if (!line || !sel) return;  // rows the therapist already sent have no inputs
    var zero = rowTotal(row) === 0;
    row.classList.toggle("zero", zero && !!sel.value);
    // Also show the choice when the server flagged this row, so it can be fixed in place.
    line.hidden = !(zero && (sel.value || line.classList.contains("has-error")));
    if (!zero) sel.value = "";
  }
  function bindRow(row) {
    refreshRow(row);
    var rm = row.querySelector(".remove-row");
    if (rm) rm.addEventListener("click", function () { row.remove(); refreshAttachments(); });
  }
  form.querySelectorAll(".therapist:not(.therapist-locked)").forEach(bindRow);

  var addBtn = document.getElementById("add-therapist-btn");
  if (addBtn) {
    addBtn.addEventListener("click", function () {
      var pick = document.getElementById("add-therapist");
      var id = pick.value;
      if (!id) return;
      if (form.querySelector('.therapist[data-tid="' + id + '"]')) return;
      var tpl = document.getElementById("tpl-" + id);
      var node = tpl.content.firstElementChild.cloneNode(true);
      pick.parentNode.parentNode.parentNode.insertBefore(node, pick.parentNode.parentNode);
      var none = document.getElementById("no-rows");
      if (none) none.hidden = true;
      bindRow(node);
      pick.value = "";
    });
  }

  // ---- zero-session pop-up -----------------------------------------------
  var dlg = document.getElementById("zero-dialog");
  function askZero(rows, done) {
    if (!rows.length) return done(true);
    var row = rows[0];
    document.getElementById("zero-name").textContent = row.dataset.name;
    dlg.querySelectorAll('input[name="zero_choice"]').forEach(function (r) { r.checked = false; });
    document.getElementById("zero-error").hidden = true;
    var ok = document.getElementById("zero-ok");
    var back = document.getElementById("zero-back");
    function cleanup() { ok.onclick = null; back.onclick = null; }
    ok.onclick = function () {
      var picked = dlg.querySelector('input[name="zero_choice"]:checked');
      if (!picked) { document.getElementById("zero-error").hidden = false; return; }
      row.querySelector("select.status").value = picked.value;
      refreshRow(row);
      cleanup();
      dlg.close();
      askZero(rows.slice(1), done);
    };
    back.onclick = function () {
      cleanup();
      dlg.close();
      var first = row.querySelector("input.count");
      if (first) first.focus();
      done(false);
    };
    dlg.showModal();
  }

  // ---- attachments: fingerprint check ------------------------------------
  var dupUrl = form.dataset.dupUrl;
  async function sha256(file) {
    var buf = await file.arrayBuffer();
    var hash = await crypto.subtle.digest("SHA-256", buf);
    return Array.from(new Uint8Array(hash)).map(function (b) { return b.toString(16).padStart(2, "0"); }).join("");
  }
  form.querySelectorAll("input.att").forEach(function (input) {
    input.addEventListener("change", async function () {
      var box = input.parentNode.querySelector(".dup");
      box.innerHTML = "";
      var up = input.parentNode.querySelector(".upload");
      if (up) {
        var names = Array.prototype.map.call(input.files, function (f) { return f.name; });
        up.classList.toggle("has-files", names.length > 0);
        up.querySelector(".t1").textContent = names.length ? names.length + (names.length > 1 ? " files added" : " file added") : "Take photo or choose file";
        up.querySelector(".upload-names").textContent = names.length ? names.join(", ") + " · tap to change" : "Nothing added yet";
      }
      if (!window.crypto || !crypto.subtle) return;
      for (var i = 0; i < input.files.length; i++) {
        var f = input.files[i];
        if (f.size > 10 * 1024 * 1024) {
          box.insertAdjacentHTML("beforeend", '<div class="msg error"></div>');
          box.lastChild.textContent = f.name + " is larger than 10 MB.";
          continue;
        }
        try {
          var h = await sha256(f);
          var r = await fetch(dupUrl + "?sha256=" + h, { credentials: "same-origin" });
          var j = await r.json();
          if (j.duplicate) {
            box.insertAdjacentHTML("beforeend", '<div class="msg warning"></div>');
            box.lastChild.textContent = f.name + ": " + j.message;
          }
        } catch (e) { /* the server checks again on submit */ }
      }
    });
  });

  // ---- submit ------------------------------------------------------------
  var confirmedZero = false;
  form.addEventListener("submit", function (e) {
    if (confirmedZero) return;
    var problems = [];
    form.querySelectorAll("input.amount").forEach(function (i) {
      if (i.value.trim() === "") problems.push("Enter an amount for " + i.closest(".money-row").querySelector("label").textContent + " (0 if none).");
    });
    form.querySelectorAll("input.count").forEach(function (i) {
      if (i.value === "") return;
      var n = Number(i.value), max = i.max === "" ? Infinity : Number(i.max);
      if (!Number.isInteger(n) || n < 0) problems.push(i.closest(".therapist").dataset.name + ": whole numbers only.");
      else if (n > max) problems.push(i.closest(".therapist").dataset.name + ": " + i.labels[0].textContent + " is over the limit.");
    });
    form.querySelectorAll("input.att[data-required]").forEach(function (i) {
      if (!attachmentNeeded(i.closest(".attach"))) return;
      var kept = Array.prototype.some.call(i.parentNode.querySelectorAll("input.remove-att"), function (c) { return !c.checked; });
      if (!i.files.length && !kept) problems.push("Attach the " + i.dataset.label + ".");
    });
    var box = document.getElementById("form-problems");
    box.innerHTML = "";
    if (problems.length) {
      e.preventDefault();
      var div = document.createElement("div");
      div.className = "msg error";
      var ul = document.createElement("ul");
      ul.style.margin = "0";
      problems.forEach(function (p) { var li = document.createElement("li"); li.textContent = p; ul.appendChild(li); });
      div.appendChild(ul);
      box.appendChild(div);
      return;
    }
    var zeroRows = Array.prototype.filter.call(form.querySelectorAll(".therapist:not(.therapist-locked)"), function (row) {
      var half = row.querySelector("input.half");
      return rowTotal(row) === 0 && !row.querySelector("select.status").value && !(half && half.checked);
    });
    if (zeroRows.length) {
      e.preventDefault();
      askZero(zeroRows, function (allAnswered) {
        if (allAnswered) {
          confirmedZero = true;
          document.getElementById("submit-btn").disabled = true;
          form.submit();
        }
      });
      return;
    }
    document.getElementById("submit-btn").disabled = true;
  });
})();
