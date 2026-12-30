# 🌱 Git Gardener

Checks the health of a Git repository, explains what it finds, and cleans up only what you approve. It needs Python 3.10+ and Git 2.38+, and no other packages. If the GitHub CLI (`gh`) is installed and signed in, it checks pull requests too.

The goal is a healthy repository, not a small one. A healthy repository gets the answer "No cleanup required", and nothing is touched.

![The same repository before and after a cleanup, as a 3D tree](docs/compare.png)

*A demo repository: 20 branches now on the left, and the projected 14 after cleanup on the right.*

## Highlights

- **Finds merged work that Git misses**: squash merges, rebase merges and cherry-picks, not only merge commits.
- **Explains every answer**: each branch gets Keep, Review or Safe to delete, with the reason.
- **Reads pull requests**: a branch with an open or draft PR is always kept.
- **Checks its own work**: a fresh scan after each change confirms the result, and every change comes with an undo command.
- **Shows it as a 3D tree** that grows during the scan and compares before with after.
- **Has no dependencies**: one Python file, and one HTML page drawn with plain WebGL 2.

To try it without installing anything, open the website in [`site/`](site). It runs the real dashboard in your browser on a recorded demo repository, with a short guide from installing to maintaining your tree:

```bash
python3 -m http.server 8000 --bind 127.0.0.1 -d site    # then open http://127.0.0.1:8000
```

## Quick start

Clone this repository, then run this inside its folder:

```bash
python3 gitgardener.py dashboard -C /path/to/any/repo
```

It starts in Suggestion Only mode, so it changes nothing.

## Dashboard

```bash
python3 gitgardener.py dashboard -C /path/to/repo
```

A 3D tree grows in your browser while the repository is scanned. The trunk is your main branch, and each labelled limb is one real branch. Older branches sit lower on the trunk.

### Modes

| Mode | What it does |
|---|---|
| **Suggestion Only** (the start mode) | Scans, advises, shows the Git commands and projects the result. It never changes the repository. It does not even fetch: it only asks the remotes for their branch list. |
| **Manual Cleanup** | You choose each change, see its command and risk, and confirm it. A fresh scan then checks the result. |
| **Auto Cleanup** | In progress. It is shown but cannot be turned on. |

The server enforces the mode, so in Suggestion Only it refuses every request that would change something.

### Branch states

| In the garden | Status | Meaning |
|---|---|---|
| Green limb | 🌳 Protected, 🌿 Active | Base, checked out or matched by your patterns; or in use. An open or draft PR keeps a branch in use, whatever its age |
| Yellow limb | 🌻 Needs attention | In use, but in trouble: conflicts, diverged, duplicate, lost its parent, or its PR has a problem or was closed |
| Orange limb | 🍂 Merged | Its work is in a base branch |
| Dry limb | 🥀 Stale | Not merged, no activity for 30 days |
| Bare limb | 🪵 Dead | Not merged, no activity for 90 days |
| Leaves on the grass | 🍁 Fallen | Not merged, and deleted on the remote |

Each branch gets **Keep**, **Review** or **Safe to delete**, with the reason. "Safe to delete" needs proof that the work reached a base branch, by a merge, squash, rebase or cherry-pick, or through a merged PR. When in doubt, the advice is Review.

Git's own `git cherry` ignores whitespace, so it can call Python code merged when only its indentation differs. Git Gardener compares the exact text instead.

**Tree health** is the average over all branches: a healthy branch counts fully, one that needs attention counts half, and leftovers count nothing. Repairing a branch helps at least as much as deleting it, and deleting a healthy branch never helps.

### Sections

- **Branches**: details, compare, prune, fast-forward, rebase, merge, resolve conflicts, rename, new branch, and Always keep.
- **Advice**: what is wrong, why it matters, what to do, the risk, and the commands. Fixed rules decide this, not an AI model, so the same repository always gets the same advice.
- **Repository**: uncommitted and unpushed work, size, large files, worktrees, tags, setup problems, settings, and reports as HTML, JSON or CSV. Print the HTML report to get a PDF.
- **History**: every change with the state before it, the commands, the checks and the undo commands.

Rebase, merge and conflict resolution run in a temporary folder, so your open files are not touched. The exception is a merge into a branch that you have open: it needs a clean folder. Nothing is ever pushed by these actions, and nothing is force-pushed.

`--save tree.html` writes a view-only copy to share. It contains branch, tag and file names, author names and PR links.

### How the tree is shaped

Every limb has two positions, one in an overgrown tree and one in a shaped tree. The less clutter there is, the closer the garden moves to the shaped one. Limbs that remain are turned to stand at equal angles, each moving as little as possible.

The rounded canopy, grass, fence and flowers are scenery. They fill out as the repository gets cleaner, but they are never labelled, counted or clickable as branches.

The page is drawn with plain WebGL 2, with no libraries and nothing loaded from the internet. The server listens only on your own computer and needs the secret link it prints.

## Use

```bash
python3 gitgardener.py scan -C /path/to/repo     # look; deletes nothing
python3 gitgardener.py clean -C /path/to/repo    # choose, dry run, confirm, delete
python3 gitgardener.py report -C /path/to/repo   # save an HTML report (-o FILE.csv, .json or .md)
python3 gitgardener.py history -C /path/to/repo  # earlier cleanups; add an id to see one
```

To run it as `git gardener` in any repository, add an alias (use the real path):

```bash
git config --global alias.gardener '!python3 /path/to/gitgardener.py'
```

Or install it with `pipx install .`

More ways to clean:

```bash
git gardener clean --merged --dry-run            # show the plan and stop
git gardener clean --merged --yes                # for scripts
git gardener clean --stale --stale-days 90       # stale branches; asks about each risky one
git gardener clean --merged --scope all          # include remote branches
git gardener clean old-idea --approve old-idea   # allow one unmerged branch
```

## Settings

Saved per repository (add `--global` for all of them):

```bash
git config --add gardener.protect 'release/*'
git config gardener.staleDays 60
git config gardener.deadDays 180
git config --add gardener.base trunk
```

By default, a branch counts as merged when its work is in the remote's default branch, `main`, `master` or `develop`.

## Safety

- Every `clean` prints a dry run before it deletes anything.
- Protected branches cannot be deleted, even with `--approve`.
- Unmerged work, unpushed work and open PRs need approval branch by branch. `--yes` does not cover them.
- Remote branches are left alone unless you add `--scope` or name one.
- If a branch changes after the scan, it is not deleted. This also holds for remote branches.
- Before a change, the state of every branch is saved. If that fails, nothing is deleted.
- After a change, a fresh scan checks that the chosen branches are gone, on the remote too, and that protected branches, other branches and their commits are still there. An improvement is reported only when this confirms it.
- Each cleanup saves a report with restore commands in `.git/gardener/`. They work until Git garbage-collects the commits, often about two weeks for unmerged work, so restore soon.
- Untracked files are counted but never deleted, because that cannot be undone. Tags are never suggested for deletion.

From the command line, `scan` and `clean` fetch from your remotes but do not prune. Use `--no-fetch` to stay offline and `--no-pr` to skip GitHub.

A scan of 1,500 branches takes about 11 seconds on an 8-core computer.

## How it works

1. **Scan**: reads every local and remote branch, and pull requests through `gh`.
2. **Compare**: fingerprints the exact changes on each branch and looks for them in the base branch. The working data goes to a temporary folder, not into your repository.
3. **Advise**: fixed rules turn those facts into a status, a recommendation and a reason.
4. **Change**: only what you confirm, after the state of every branch is saved.
5. **Verify**: scans again and checks that nothing else was lost.

| File | What is in it |
|---|---|
| `gitgardener.py` | Scanner, rules, cleanup, verification, command line and local server |
| `dashboard.html` | The 3D tree and the dashboard |
| `test_gitgardener.py` | 70 tests, run against real temporary Git repositories |
| `site/` | The demo website. `python3 site/build.py` records it again after a change to the tool |
| `vercel.json` | Tells Vercel to publish `site/` as it is, with no build |
| `docs/` | Screenshot and a view-only copy made with `--save` |

## Tests

```bash
python3 -m unittest -v
```

The tests need only Python and Git. GitHub answers are simulated.
