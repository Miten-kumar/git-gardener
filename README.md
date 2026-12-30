# 🌱 Git Gardener

Checks the health of a Git repository, explains what it finds, and cleans up only what you approve. It needs Python 3.10+ and Git 2.38+, and no other packages. If the GitHub CLI (`gh`) is installed and signed in, it checks pull requests too.

The goal is a healthy repository, not a small one. A healthy repository gets the answer "No cleanup required", and nothing is touched.

**[Try the live demo](https://git-gardener-bice.vercel.app)**: the real dashboard on a demo repository, in your browser.

![The same repository before and after a cleanup, as a 3D tree](docs/compare.png)

*A demo repository: 20 branches now on the left, and the projected 14 after cleanup on the right.*

## Highlights

- **Finds merged work that Git misses**: squash merges, rebase merges and cherry-picks, not only merge commits.
- **Explains every answer**: each branch gets Keep, Review or Safe to delete, with the reason.
- **Reads pull requests**: a branch with an open or draft PR is always kept.
- **Checks its own work**: a fresh scan after each change confirms the result, and `garden undo` brings deleted branches back.
- **Shows it as a 3D tree** that grows during the scan and compares before with after.
- **Has no dependencies**: one Python file, and one HTML page drawn with plain WebGL 2.

The live demo is the website in [`site/`](site), with a short guide from installing to maintaining your tree. To run it on your own computer:

```bash
python3 -m http.server 8000 --bind 127.0.0.1 -d site    # then open http://127.0.0.1:8000
```

## Quick start

### Install Python and Git

You need Python 3.10 or newer and Git 2.38 or newer. Check what you have:

```bash
python3 --version      # on Windows: python --version
git --version
```

If both show a new enough version, go to [Start Git Gardener](#start-git-gardener). Otherwise install them for your system.

**Windows** (in PowerShell)

```powershell
winget install 9NQ7512CXL7T -e
winget install --id Git.Git -e --source winget
```

The first line installs the official Python install manager, which downloads Python itself the first time you run `python`. Without `winget`, use the downloads from [python.org](https://www.python.org/downloads/) and [git-scm.com](https://git-scm.com/install/windows).

**macOS** (with [Homebrew](https://brew.sh))

```bash
brew install python git
```

Without Homebrew, use the installer from [python.org](https://www.python.org/downloads/), and run `xcode-select --install` for Git. The `python3` that comes with macOS is often too old.

**Ubuntu and Debian**

```bash
sudo apt update
sudo apt install python3 git
```

Ubuntu 22.04 has an older Git, so add the Git team's own package source there:

```bash
sudo add-apt-repository ppa:git-core/ppa
sudo apt update
sudo apt install git
```

Ubuntu 20.04 and Debian 11 are too old, because their Python is older than 3.10.

**Fedora**: `sudo dnf install python3 git`. **Arch**: `sudo pacman -S python git`.

Then **open a new terminal** and check both versions again.

### Start Git Gardener

```bash
git clone https://github.com/Miten-kumar/git-gardener.git
cd git-gardener
python3 gitgardener.py      # on Windows: python gitgardener.py
```

Your browser opens. Paste the path of a repository, or click through your folders and choose one. Git Gardener checks that it is a real Git repository with branches, then scans it and grows the tree. If something is wrong with the path, it says what. To look at another repository, choose **Change repository**.

It starts in Suggestion Only mode, which never changes your repository. Stop it with Ctrl+C in the terminal.

### If something goes wrong

| What you see | What to do |
|---|---|
| `python3: command not found` | Install Python as shown above, then open a new terminal |
| On Windows, `python3` or `python` is not found | Use `python`, not `python3`. If that fails too, try `py gitgardener.py`, or install Python as shown above and open a new terminal |
| `git: command not found`, or `Git is not installed` | Install Git as shown above, then open a new terminal |
| `needs Python 3.10 or newer` | Install a newer Python. On macOS, run `brew install python` and open a new terminal |
| `Git 2.38 or newer is needed` | Update Git. On Ubuntu 22.04, use the extra package source above |
| `can't open file ... gitgardener.py` | You are in another folder. Run `cd git-gardener` first |
| `destination path 'git-gardener' already exists` | You have it already. Run `cd git-gardener`, then `git pull` to update it |
| The browser does not open | Copy the whole link from the terminal into your browser |
| `Open the link that git-gardener printed in the terminal` | The link was not complete. Copy it with everything after `token=` |

Git Gardener is developed and tested on Linux. It is written to run on macOS and Windows too, but has not been tested there yet.

### Optional: use it in the terminal

Run this once inside the `git-gardener` folder. It makes the short command `garden` available everywhere:

```bash
mkdir -p ~/.local/bin && ln -sfn "$PWD/gitgardener.py" ~/.local/bin/garden
```

Then go to any repository and run `garden tree`. If `garden` is not found, open a new terminal. If you move the `git-gardener` folder, run the line again. On Windows, or if you prefer pipx, use `pipx install .` instead.

If you already have another tool called `garden` (garden.io has one), use a different name for the link, such as `git-gardener`. Without any link, `python3 gitgardener.py tree -C /path/to/repo` does the same.

## Commands

| Command | What it does |
|---|---|
| `garden tree` | Draws the branches as a tree, the newest at the top |
| `garden scan` | Lists every branch by condition, with its age and risks |
| `garden why BRANCH` | Explains the advice for one branch |
| `garden clean` | Lets you choose, shows a dry run, asks, deletes, then checks the result |
| `garden sync` | Merges local branches with newer commits from their remote copies |
| `garden undo` | Brings back what the latest cleanup deleted |
| `garden history` | Lists earlier changes, with their commands and undo commands |
| `garden check` | Fails when the health is too low, for scripts and CI |
| `garden report` | Saves an HTML, Markdown, JSON or CSV report |
| `garden dashboard` | Opens the 3D tree of this repository |
| `garden` | Opens the browser to choose a repository |

They work on the repository you are in. Add `-C /path/to/repo` for another one, and `-h` for all options.

```text
$ garden tree

🌳 shop   health 40 of 100  ████████░░░░░░░░░░░░
│
├── 🌳 chore/build        checked out now
├── 🌳 hotfix/cart        checked out now
├── 🌻 feature/profile    it has diverged from its remote copy (1 ahead, 1 behind)
├── 🌻 feature/dark-mode  it conflicts with origin/main in 1 file
├── 🌿 feature/payments   active 1 day ago
├── 🌿 feature/search     active 3 days ago
├── 🌿 feature/reviews    active 6 days ago
├── 🍂 fix/typo           safe to delete; merged into origin/main
├── 🍂 fix/checkout       safe to delete; merged into origin/main
├── 🍂 chore/deps         safe to delete; merged into origin/main
├── 🍂 feature/coupons    safe to delete; squash-merged into origin/main; inactive 33 days
├── 🍂 feature/login      safe to delete; merged into origin/main; inactive 40 days
├── 🍁 fix/header         deleted on remote; inactive 65 days
├── 🥀 feature/wishlist   inactive 70 days
├── 🥀 spike/graphql      inactive 88 days
├── 🍂 feature/cart       safe to delete; squash-merged into origin/main; deleted on remote; inactive 95 days
├── 🪵 experiment-ai      inactive 120 days
├── 🪵 old/redesign       inactive 160 days
├── 🌳 develop            base branch
│
┴ main

6 branches can be removed safely.
```

## Dashboard

```bash
garden dashboard
```

A 3D tree grows in your browser while the repository is scanned. The trunk is your main branch, and each labelled limb is one real branch. Older branches sit lower on the trunk.

Drag to turn the tree and scroll to zoom. **Hide names** removes the branch labels, and the line between the tree and the list changes their sizes (double-click it to reset). Clouds drift by, a few birds cross the sky now and then, and dark mode has stars. They are only decoration, and stay still or away when your system asks for reduced motion.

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

- **Branches**: details, compare, prune, sync, fast-forward, rebase, merge, resolve conflicts, rename, new branch, and Always keep.
- **Advice**: what is wrong, why it matters, what to do, the risk, and the commands. Fixed rules decide this, not an AI model, so the same repository always gets the same advice.
- **Repository**: uncommitted and unpushed work, size, large files, worktrees, tags, setup problems, settings, and reports as HTML, JSON or CSV. Print the HTML report to get a PDF.
- **History**: every change with the state before it, the commands, the checks and the undo commands.

Rebase, merge and conflict resolution run in a temporary folder, so your open files are not touched. The exception is a merge into a branch that you have open: it needs a clean folder. Nothing is ever pushed by these actions, and nothing is force-pushed.

`--save tree.html` writes a view-only copy to share. It contains branch, tag and file names, author names and PR links.

### How the tree is shaped

Every limb has two positions, one in an overgrown tree and one in a shaped tree. The less clutter there is, the closer the garden moves to the shaped one. Limbs that remain are turned to stand at equal angles, each moving as little as possible.

The rounded canopy, grass, fence and flowers are scenery. They fill out as the repository gets cleaner, but they are never labelled, counted or clickable as branches.

The page is drawn with plain WebGL 2, with no libraries and nothing loaded from the internet. The server listens only on your own computer and needs the secret link it prints.

## Cleaning up and undoing

```bash
garden clean                                  # choose, dry run, confirm, delete
garden clean --merged --dry-run               # show the plan and stop
garden clean --merged --yes                   # for scripts
garden clean --stale --stale-days 90          # stale branches; asks about each risky one
garden clean --merged --scope all             # include remote branches
garden clean old-idea --approve old-idea      # allow one unmerged branch
```

`garden undo` shows what would come back and asks first. It asks separately before it pushes branches back to a remote, because that affects everyone. It never replaces a branch that has the same name now, and it scans again to confirm the result. To undo an older cleanup, add its id from `garden history`.

## Diverged branches

A branch has diverged when your copy and the remote copy both have commits that the other lacks. A plain push then fails, and a force-push would delete the remote's commits.

```bash
garden sync               # every branch that needs it: plan, confirm, merge
garden sync feature/x     # only this one
garden sync --dry-run     # show the plan and stop
```

| What it finds | What it does |
|---|---|
| Only the remote has new commits | Fast-forwards your copy |
| Both sides have new commits | Merges the remote's commits into your copy |
| Both changed the same lines | Changes nothing, and names the files to merge by hand |
| One copy was rebased, amended or force-pushed | Changes nothing, and says how to continue. A merge would bring removed commits back |

It never pushes. It scans again to confirm the result, then shows the push command. `garden history` has the command that takes a sync back.

## In CI

`garden check` exits with 1 when the health is below `--min-health` (70 by default). For example, in a GitHub Actions job:

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0        # the whole history, or merged branches cannot be recognised
- run: git clone --depth 1 https://github.com/Miten-kumar/git-gardener.git /tmp/git-gardener
- run: python3 /tmp/git-gardener/gitgardener.py check --min-health 70
  env:
    GH_TOKEN: ${{ github.token }}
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
- Each cleanup saves a report with restore commands in `.git/gardener/`. They, and `garden undo`, work until Git garbage-collects the commits, often about two weeks for unmerged work, so restore soon.
- Untracked files are counted but never deleted, because that cannot be undone. Tags are never suggested for deletion.

From the command line, `scan` and `clean` fetch from your remotes but do not prune. Use `--no-fetch` to stay offline and `--no-pr` to skip GitHub.

A scan of 1,500 branches takes about 11 seconds on an 8-core computer.

## How it works

1. **Scan**: reads every local and remote branch, and pull requests through `gh`.
2. **Compare**: looks in the base branch for changes to the same files, then fingerprints those changes and compares them exactly. Large repositories stay quick, because most patches never have to be read. The working data goes to a temporary folder, not into your repository.
3. **Advise**: fixed rules turn those facts into a status, a recommendation and a reason.
4. **Change**: only what you confirm, after the state of every branch is saved.
5. **Verify**: scans again and checks that nothing else was lost.

| File | What is in it |
|---|---|
| `gitgardener.py` | Scanner, rules, cleanup, verification, command line and local server |
| `dashboard.html` | The 3D tree and the dashboard |
| `test_gitgardener.py` | 98 tests, run against real temporary Git repositories |
| `site/` | The demo website. `python3 site/build.py` records it again after a change to the tool |
| `vercel.json` | Tells Vercel to publish `site/` as it is, with no build |
| `docs/` | Screenshot and a view-only copy made with `--save` |

## Tests

```bash
python3 -m unittest -v
```

The tests need only Python and Git. GitHub answers are simulated.
