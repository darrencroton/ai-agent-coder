
"use strict";
// The page is complete without this script. It adds the reader's own clock: times in their
// zone, how long ago, and a warning once the promised time of the next update has passed.

function isLate(due, now) {
  return now > Date.parse(due);
}

function span(ms) {
  const minutes = Math.max(0, Math.round(ms / 60000));
  const [count, unit] =
    minutes < 90 ? [minutes, "minute"] : minutes < 2880 ? [Math.round(minutes / 60), "hour"] : [Math.round(minutes / 1440), "day"];
  return count + " " + unit + (count === 1 ? "" : "s");
}

if (typeof document !== "undefined") {
  const all = (selector) => Array.from(document.querySelectorAll(selector));
  const byId = (id) => document.getElementById(id);
  const moments = all("time[data-moment]").map((element) => ({
    element,
    written: element.textContent,
    at: new Date(element.dateTime),
  }));
  const local = new Intl.DateTimeFormat("en-GB", {
    day: "numeric", month: "long", year: "numeric", hour: "2-digit", minute: "2-digit", timeZoneName: "short",
  });
  let asWritten = false;

  const showTimes = () => {
    for (const { element, written, at } of moments) {
      const mine = local.format(at).replace(" at ", ", ");
      element.textContent = asWritten ? written : mine;
      element.title = asWritten ? mine : written;
    }
  };

  const showAge = () => {
    const now = Date.now();
    const updated = byId("updated");
    if (updated) {
      const time = updated.querySelector("time");
      let ago = updated.querySelector("span");
      if (!ago) {
        ago = document.createElement("span");
        time.after(ago);
      }
      ago.textContent = " (" + span(now - Date.parse(time.dateTime)) + " ago)";
    }
    const due = byId("due");
    if (due && isLate(due.dataset.due, now) && !due.dataset.late) {
      due.dataset.late = "yes";
      const warning = document.createElement("strong");
      warning.textContent = "This page may be out of date. ";
      byId("fresh").prepend(warning);
      byId("fresh").classList.add("late");
      byId("state").classList.add("late");
      byId("state").prepend("When last updated: ");
      byId("now-heading").textContent = "When last updated";
      due.replaceChildren("An update was promised by ", due.querySelector("time"), " and has not come. Reload to check.");
    }
    for (const line of all("p[data-due]")) {
      if (isLate(line.dataset.due, now) && !line.classList.contains("late")) {
        line.classList.add("late");
        line.append(" An update is overdue, so this may be out of date.");
      }
    }
    for (const line of all("[data-latest]")) {
      // A day's grace, because the range is in days and the reader may be far away.
      if (!line.dataset.past && now > Date.parse(line.dataset.latest) + 2 * 86400000) {
        line.dataset.past = "yes";
        line.append(" This time has passed, and the estimate has not been revised.");
      }
    }
  };

  const zones = byId("zones");
  if (zones && moments.length) {
    const words = document.createTextNode("");
    const button = document.createElement("button");
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const say = () => {
      words.data = asWritten ? "Times are shown as they were written. " : `Times are shown in your time zone (${zone}). `;
      button.textContent = asWritten ? "Show them in my time zone" : "Show them as they were written";
    };
    button.type = "button";
    button.addEventListener("click", () => {
      asWritten = !asWritten;
      showTimes();
      say();
    });
    zones.append(words, button);
    say();
  }

  addEventListener("beforeprint", () => all("details").forEach((details) => (details.open = true)));

  all(".no-script").forEach((element) => element.remove());
  showTimes();
  showAge();
  setInterval(showAge, 60000);
}
