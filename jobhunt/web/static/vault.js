/* Connections page: live search across the local Unbrowse password manager vault.
 * Uses textContent/DOM builders only (strict CSP, zero inline HTML interpolation). */
(function () {
  var searchEl = document.getElementById("vaultSearch");
  var jobOnlyEl = document.getElementById("vaultJobOnly");
  var tbody = document.getElementById("vaultRows");
  var countEl = document.getElementById("vaultShownCount");
  var kindEl = document.getElementById("v_kind");
  var pwWrap = document.getElementById("v_pw_wrap");
  var pwInput = document.getElementById("v_password");

  function syncKind() {
    if (!kindEl || !pwWrap || !pwInput) return;
    var derived = kindEl.value === "derived";
    pwWrap.hidden = derived;
    pwInput.required = !derived;
    if (derived) pwInput.value = "";
  }
  if (kindEl) {
    kindEl.addEventListener("change", syncKind);
    syncKind();
  }

  if (!searchEl || !tbody) return;
  var timer = null;

  function makeForm(action, fields, btnText, btnClass) {
    var f = document.createElement("form");
    f.method = "post";
    f.action = action;
    f.className = "inline";
    Object.keys(fields).forEach(function (k) {
      var inp = document.createElement("input");
      inp.type = "hidden";
      inp.name = k;
      inp.value = fields[k];
      f.appendChild(inp);
    });
    var b = document.createElement("button");
    b.className = btnClass;
    b.textContent = btnText;
    f.appendChild(b);
    return f;
  }

  function renderRows(items, total) {
    while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
    if (countEl) {
      countEl.textContent = "Showing " + items.length + " of " + total;
    }
    if (!items.length) {
      var trEmpty = document.createElement("tr");
      var tdEmpty = document.createElement("td");
      tdEmpty.colSpan = 5;
      tdEmpty.className = "muted";
      tdEmpty.textContent = "No matching logins in your vault.";
      trEmpty.appendChild(tdEmpty);
      tbody.appendChild(trEmpty);
      return;
    }
    items.forEach(function (item) {
      var tr = document.createElement("tr");
      var tdSite = document.createElement("td");
      var b = document.createElement("b");
      b.textContent = item.site;
      tdSite.appendChild(b);
      if (item.is_job_site) {
        var tag = document.createElement("span");
        tag.className = "pill";
        tag.textContent = "job site";
        tdSite.appendChild(document.createTextNode(" "));
        tdSite.appendChild(tag);
      }
      tr.appendChild(tdSite);

      var tdAcct = document.createElement("td");
      tdAcct.textContent = item.account;
      tr.appendChild(tdAcct);

      var tdKind = document.createElement("td");
      var badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = item.source && item.source !== "vault" ? item.source : item.kind;
      tdKind.appendChild(badge);
      if (item.has_code) {
        var cBadge = document.createElement("span");
        cBadge.className = "badge Applied";
        cBadge.textContent = "2FA code";
        tdKind.appendChild(document.createTextNode(" "));
        tdKind.appendChild(cBadge);
      }
      tr.appendChild(tdKind);

      var tdStatus = document.createElement("td");
      var st = document.createElement("span");
      st.className = "badge " + (item.blocked ? "LoggedOut" : "LoggedIn");
      st.textContent = item.blocked ? "Blocked" : "Ready";
      tdStatus.appendChild(st);
      tr.appendChild(tdStatus);

      var tdAct = document.createElement("td");
      tdAct.className = "right nowrap";
      tdAct.appendChild(makeForm(
        "/accounts/vault/block",
        { site: item.site, blocked: item.blocked ? "0" : "1" },
        item.blocked ? "Allow" : "Block",
        "btn small"
      ));
      if (item.source === "vault" && item.kind === "derived") {
        tdAct.appendChild(document.createTextNode(" "));
        tdAct.appendChild(makeForm(
          "/accounts/vault/rotate",
          { site: item.site, account: item.account },
          "Rotate",
          "btn small"
        ));
      }
      if (item.source === "vault") {
        tdAct.appendChild(document.createTextNode(" "));
        tdAct.appendChild(makeForm(
          "/accounts/vault/delete",
          { site: item.site, account: item.account },
          "Remove",
          "btn small danger"
        ));
      }
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  }

  function runSearch() {
    var q = encodeURIComponent(searchEl.value || "");
    var only = jobOnlyEl && jobOnlyEl.checked ? "1" : "0";
    fetch("/api/vault/search?q=" + q + "&job_only=" + only + "&limit=40")
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (data && data.connected) renderRows(data.items || [], data.total || 0);
      })
      .catch(function () {});
  }

  searchEl.addEventListener("input", function () {
    clearTimeout(timer);
    timer = setTimeout(runSearch, 180);
  });
  if (jobOnlyEl) jobOnlyEl.addEventListener("change", runSearch);
})();
