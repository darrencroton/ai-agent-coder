# What is shown, and what is never shown

[SKILL.md](../SKILL.md) has the rule: show everything except security-related content, and hold for a time what would spoil the work. Do not withhold something because it is unflattering, uncertain or unfinished: say that it is. Nobody is named who has not agreed.

When you hold something, remember that the page's readers include the agents doing the work. When the time comes, publish it and remove its `held` entry.

## Limits that the user sets

Record what they asked for in `visibility`. `leave_out` names the sections that must stay empty, and `note` says so to the reader, in words that the user would accept.

| They say | Record |
|---|---|
| "Progress only" | `"leave_out": ["results", "decisions", "ideas", "figures"]` |
| "Hold results until I release them" | `"leave_out": ["results", "figures"]`, and a `held` entry |
| "Don't show the cost" | `"leave_out": ["resources"]` |
| Anything finer ("don't say where the sites are") | `"leave_out": []` with the rule in `note` |

The script refuses a section that is left out. **It cannot tell that a result is given away in an update, a part's summary or `now`, or that a finer rule is broken. That is for whoever writes.** Keep what is held somewhere private: the data file is public. Changing these limits after approval needs the user's yes again.

## The check before every publish

It always runs, and nothing turns it off. `check` and `preview` run it too.

1. The page is made only from `dashboard.json`, `site.json` and the listed figures. An unknown field is an error.
2. Figures are stripped of hidden information (place, camera, author, program). What cannot be cleaned is refused, and so is an SVG that contains a script or refers to anything outside itself. Colour profiles go too, so a colour can shift very slightly.
3. Every file to be published is scanned, with its name, and so are the commit's message and author. Exactly those files are committed. The scan looks for the common forms of credentials and private keys, email addresses, telephone numbers, home and other absolute paths, private network addresses and host names, and this computer's own name and home folder.
4. It also looks for the user's **private list**: one name or phrase on each line of an ordinary text file beside the clone, named after it: `agent-dashboards-private-terms.txt` for a clone called `agent-dashboards`. Case, hyphens and underscores make no difference. Suggest one whenever the work involves people, places or partners that must not appear. Never move it into the clone.

A report names the place and the kind of leak, and for the private list its line, but never the text. Reword a false alarm.

**What it cannot catch:**

- words, names or faces inside a PNG, JPEG or WebP picture: look at every figure before you add it;
- a person's name, a postal address, or any private fact that is not on the private list;
- a credential of a form that it does not know, or one that is split or disguised;
- a term that is misspelt, translated or paraphrased;
- a held result that is hinted at;
- what a linked page shows.

It is a net under careful writing and does not replace it. The approval is a record that the agent makes, and nothing proves that the user gave it. Times carry the zone of the computer that wrote them, which hints at where it is.

## If something leaks

1. **Stop publishing, and tell the user at once** what was exposed, where, and since when.
2. **A credential is used up:** have it cancelled and replaced first. Nothing else makes it safe.
3. Take the text out and run `publish`. Replace the text of an update and keep its time. A figure taken out of `figures` leaves the published files at the next publish.
4. **That does not undo it.** The old version, figures included, stays in the repository's history, in copies, and perhaps in caches. Only the user can decide whether to delete the repository or to ask GitHub for help ([removing sensitive data](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository)). Never rewrite history on your own initiative.
5. Add the term to the private list.
