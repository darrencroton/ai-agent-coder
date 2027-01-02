---
name: dashboard
description: Make and keep a public web page on which the user, and anyone they send it to, can follow work that AI agents are doing - what it is, what is happening now, what is done and by whom, what comes next and when, results and figures, problems, and what it costs. Publishes to a GitHub repository with GitHub Pages. Use when the user asks for a dashboard, a progress or status page, or a public log of a plan, campaign, paper, data job or any other agent work, and when such a page needs an update. Not for data analysis dashboards or a one-off written summary.
---

# Dashboard

One data file for each project becomes one calm page that a stranger can read. Agents update it when something worth telling happens, and publish by pushing to a repository that holds dashboards and nothing else.

**Show everything by default.** Ideas, descriptions, decisions, results, failures and figures all belong on the page, figures especially, and none of them needs a separate approval. Two things are kept back:

- **Security-related content, always:** credentials, contact details, private file paths and host names, other people's personal details.
- **What would spoil the work if it were seen, for a time:** sealed test material, blind work, an embargo. Say in `held` that something is held and why, and not what it is.

The user may ask for tighter limits ("progress only", "hold results until I release them"). Record them in `visibility`, and keep to them in every field ([references/safety.md](references/safety.md)).

## Commands

`python3 <skill-dir>/scripts/dashboard.py <command> NAME`, with Python 3.13+ and git. Say where the clone of the dashboards repository is with `--repo` or `DASHBOARD_REPO`. `<command> --help` lists the options.

| Command | What it does |
|---|---|
| `new NAME --title … --purpose … --next-update 1d` | Starts a dashboard. |
| `update NAME "what happened" --now "what is happening" --next-update 1d --publish` | Adds a dated update. `--part ID=STATUS`, `--state` and `--waiting-on` change those too; dropping a part needs `--why`. |
| `figure NAME plot.png --alt "…" --caption "…"` | Removes the picture's hidden information and adds it. |
| `check NAME` | Validates the data and scans all that would be published. |
| `preview NAME` | Writes the page to the clone's `preview` folder, which git ignores, and gives its address. |
| `approve NAME --said "the user's words"` | Records the user's yes, once. |
| `publish NAME` | Checks, commits, pushes, then looks once for the new version on the live site. |
| `live NAME` | Looks again, which is worth doing after ten minutes and not sooner. |

For anything else, edit `NAME/dashboard.json` in the clone ([references/data.md](references/data.md)). A wrong field is refused with what was expected. [example/dashboard.json](example/dashboard.json) is a full one.

Exit codes: `0` done; `1` fix the content; `2` stopped, and the message says why; `3` pushed but not seen live yet.

## Start a dashboard

1. **Ask only what you cannot find out:** which repository (if there is none, take the user through [references/publishing.md](references/publishing.md); they make it, not you), and whether anything should be left out. Ask whether they have a style sheet for their writing, unless you know of one.
2. **Make it** with `new`. Record any limits in `visibility`. Fill in the data file from the work's own records, following [references/writing.md](references/writing.md): why, what success means, the parts, who does them, limits, terms. Leave out what you do not know.
3. **Preview it,** read the page as a stranger would, and fix what they would not follow.
4. **Show the user the preview and wait for their yes.** Only they can give it. Then `approve` with their words, and `publish`.
5. **Write down the routine** where the work's other agents will read it (its plan, brief or handoff): the dashboard's name, the clone, who publishes, and how often.

## Keep it going

- **When:** a part starts or ends, a result, a decision, a failure, something begins to wait for a person, an estimate changes, or the promised time comes. Not for each step.
- **What:** one `update` that says what happened and what it means. Also revise `now`, the parts, estimates and resources that it changes. Attach the figure.
- **Keep the promise.** The page warns its readers once the time of the next update has passed. With no news by then, say so and promise the next one.
- **Report failures as plainly as successes.** Updates stay on the page; correct one with another.
- **One publisher.** Other agents report to it, and it alone edits and publishes ([references/publishing.md](references/publishing.md)).
- **Say "published" only on exit `0`.** On `3`, it is pushed and not seen yet.
- **At the end,** set the state to `finished` or `stopped`, with what came of the work against what success meant.

If something leaks, stop and tell the user at once: [references/safety.md](references/safety.md), *If something leaks*.
