# The data file

`NAME/dashboard.json` in the clone is the only source of the page. It is itself public, so nothing private goes in it, not even for a moment after a commit. `NAME` is the folder and the end of the web address: lower-case letters, digits and hyphens.

All text is plain: Markdown and HTML are shown as typed. A blank line (`\n\n`) starts a new paragraph. A section with nothing in it does not appear. An unknown field is an error.

**Times** carry their zone (`2030-05-01T14:00:00+01:00`) and are shown in the reader's own. Where the table says *date*, give the time too for anything that has happened, so that a reader can place it among the updates. `2030-05-01` alone is for a forecast, or when the hour is not known.

## The smallest file

```json
{
  "schema": 1,
  "title": "Can a cheap rain gauge be trusted?",
  "purpose": "Comparing twelve low-cost garden rain gauges with a professional one.",
  "state": "working",
  "now": "An agent is copying the readings from paper into a table.",
  "updated_at": "2030-05-06T09:00:00+01:00",
  "next_update_by": "2030-05-07T18:00:00+01:00",
  "updates": [
    {"at": "2030-05-06T09:00:00+01:00", "text": "Work began."}
  ]
}
```

A file that uses every field is [`../example/dashboard.json`](../example/dashboard.json).

## Always there

| Field | What it holds |
|---|---|
| `schema` | `1`, the version of this format |
| `title` | The page's name, up to 90 characters |
| `purpose` | One sentence, up to 240 characters, for someone who knows nothing of the work |
| `state` | `"planned"` (nothing has begun), `"working"`, `"waiting"`, `"paused"`, `"blocked"`, `"finished"` or `"stopped"` |
| `now` | What is happening, in two or three sentences, up to 700 characters |
| `updated_at` | Time of the latest change; `update` sets it |
| `next_update_by` | The promised time of the next update; removed once `"finished"` or `"stopped"` |
| `updates` | The history. Each has `at` (a time, which no other update shares) and `text`, and can have a `title`. Published updates stay |

## When there is something to say

Fields in *italics* are optional.

| Field | What each entry holds |
|---|---|
| `waiting_on` | `who` (a role, not a name), `what`, *`since`* (date). Needed when the state is `"waiting"` |
| `why` | Text: why the work is being done |
| `success` | `what` would count, `status` (`"not yet"`, `"met"`, `"partly met"`, `"missed"`), *`how_checked`*, *`note`* |
| `out_of_scope` | Text: what the work will not do |
| `parts` | See below |
| `total_changes` | `at` (date), `from`, `to`, `why`. Needed whenever the number of parts changes, not counting dropped ones; `update --part ID=dropped --why "…"` adds it. Published entries stay |
| `finish` | An estimate for the whole work, as below |
| `results` | `finding`, `at` (date), *`detail`*, *`how_sure`*, *`figure`* (the `file` of a figure, which then appears here), *`links`* |
| `decisions` | `decision`, `why`, `at` (date), *`by`* (a role), *`links`* |
| `ideas` | `idea`, `status` (`"open"`, `"being tried"`, `"adopted"`, `"set aside"`), *`detail`* |
| `figures` | `file`, `alt` (what it shows, for someone who cannot see it), `caption` (what to take from it), *`at`* (date). The command `figure` writes this |
| `problems` | `problem`, `status` (`"open"`, `"fixed"`, `"accepted"`), `at` (date), *`detail`* |
| `team` | `role`, `model`, `does`. For a person, the model is `a person` |
| `resources` | `label`, `used` (a number), `unit`, `covers` (what is counted, and what is not), `how_known` (`"measured"` or `"estimated"`), `as_of` (date), *`limit`* (a number) |
| `terms` | `term`, `meaning`. The first use of a term in each section links to it, in the singular or with an added "s" |
| `held` | `what` in general words, `why`, *`until`* |
| `visibility` | Limits that the user set: `leave_out`, a list of sections to keep empty (`"success"`, `"parts"`, `"finish"`, `"team"`, `"resources"`, `"results"`, `"decisions"`, `"ideas"`, `"figures"`, `"problems"`, `"links"`, which covers links everywhere), and a `note` that the page shows |
| `links` | `label`, `url` (starting `https://`) |
| `kept_by` | `role` and `model` of whoever keeps the page |

### Parts

Each entry of `parts` is a piece of the work whose end a reader could recognise, in the order in which the parts are done.

| Field | What it holds |
|---|---|
| `id` | A short name that never changes |
| `title`, `status` | The status is `"planned"`, `"working"`, `"waiting"`, `"blocked"`, `"done"` or `"dropped"` |
| *`summary`* | What it is; once done, what came of it |
| *`by`* | A list of `role` and `model`. Needed when done |
| *`checked`* | How it was checked, and by whom. Needed when done; "Not checked" is an honest answer |
| *`started`*, *`finished`* | Times, or dates if the hour is not known. `finished` is needed when done. With times, the page says how long it took |
| *`estimate`* | As below |
| *`links`* | As above |

A part that is no longer wanted becomes `"dropped"`, with the reason in its summary. It stays on the page.

### Estimates

`earliest` and `latest` (dates; `latest` runs to the end of its day), `basis` (what the range rests on), `sample` (how many finished, similar cases it rests on), `made_at` (date; when the estimate was made), and *`earlier`*: a list of the ranges that this one replaced, each with `earliest`, `latest`, `made_at` and `why_changed`.

Work the range out from how long finished parts really took, including their checking, and never from a feeling: agents judge their own speed badly. With a `sample` under 3 the page says "no estimate yet". When an estimate changes, move the old one to `earlier`. Keep a finished part's estimate, and the page says whether it held.

## The site file

`site.json`, beside the folders, holds the front page's `title` and the site's `url`, and can have an `intro`. The first `new` makes it, with a title from git's `user.name`; change it as you like.
