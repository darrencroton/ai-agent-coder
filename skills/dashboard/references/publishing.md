# Setting up and publishing

## For the user: make the repository, once

One public repository holds all of your dashboards, and nothing else. Your projects' own repositories are not touched and can stay private.

1. On GitHub, choose **New repository**. Name it, for example, `agent-dashboards`. Choose **Public** (Pages needs this on a free account), tick **Add a README file**, and create it.
2. In the new repository, open **Settings**, then **Pages**. Under **Build and deployment**, set **Source** to **Deploy from a branch**, the branch to **main** and the folder to **/ (root)**, and press **Save**.
3. Clone it to your computer, somewhere that you can see and that will stay, such as your home folder: `git clone https://github.com/YOU/agent-dashboards.git ~/agent-dashboards`
4. Every commit shows its author's name and address. In the clone, use the private address that GitHub gives you under **Settings**, **Emails**: `git config user.email "ID+YOU@users.noreply.github.com"`
5. Tell your agents where the clone is, or set `DASHBOARD_REPO` to it.

Your pages will be at `https://YOU.github.io/agent-dashboards/NAME/`, with a front page that lists them. Its title is in `site.json`. If you use a domain of your own, or another host, give the address to `new` with `--url`.

**The page is open to everyone,** and search engines may list it. A Pages site is public even when its repository is private.

## For the agent: the first time

`new`, fill in, `preview`, show the user, wait, `approve`, `publish`. The approval is kept in `approvals.json` in the clone, which git ignores, so a fresh clone needs a new one. It covers this dashboard, its `visibility` and the address that it is pushed to; if either of the last two changes, ask again. Updates after that need no approval.

## What `publish` does

1. Takes in what others have pushed. It stops if the clone holds a commit that is not on the remote.
2. Validates, draws the page and runs the [safety check](safety.md).
3. Checks the approval, the promised time and the history: a published update cannot go, and a change in the number of parts needs its entry in `total_changes`.
4. Commits exactly the files that it scanned, with your git hooks, and pushes once. If either is refused, it undoes that commit, so that nothing can go out later by accident. Your changes stay in the files.
5. Gives GitHub 90 seconds (`--wait`), then looks once for the new version of the data file on the live site. Exit `0` means that it was seen there. Exit `3` means that it is pushed and not seen yet: run `live` after ten minutes. Do not open the page sooner to check, because GitHub repeats its first answer, an error included, to every reader for ten minutes.

Publish at most once every ten minutes or so: GitHub builds a site about ten times an hour, for all of its dashboards together.

## One publisher

Several agents writing to one page would overwrite one another, so **one named agent keeps each dashboard**: usually whoever coordinates the work (in a `project-manager` campaign, the Campaign Manager).

- **Agents that report to it** do nothing new. Their reports say what they did, how it was checked and where the figures are, and the publisher writes the update.
- **Agents that do not report to it** each leave a small new text file in an agreed folder outside the clone, named with the time and the part, such as `2030-05-06T1410-cleaning.txt`. Nobody edits another's file, so nothing can clash. The publisher reads them, writes the update, and moves them to a `done` folder.

Two dashboards in one repository can have different publishers, best with a clone each.

## When it stops

| It says | Do this |
|---|---|
| Someone else has published a change to this dashboard | There are two publishers. Look at both versions, put the other's change into yours, and settle on one publisher |
| The clone holds commits that are not on the remote | Someone committed by hand. Show them to the user, who pushes or removes them |
| git push failed | Read what git said. Once it is settled, run `publish` again |
| The commit's author holds an email address | Step 4 above. Ask the user; the address is theirs |
| The live address answers with error 404 | Pages is not on yet, or it is the first build, or GitHub is repeating an early answer. Check step 2, and try again after ten minutes |
| The live page is still the earlier version after half an hour | Look at the repository's **Actions** tab for a failed build |

To take a dashboard down, the user deletes its folder on GitHub. Its history remains in the repository.
