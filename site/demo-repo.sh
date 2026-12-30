#!/usr/bin/env bash
# Creates the demo repository that the website shows: demo-repo.sh NEW_FOLDER
set -euo pipefail
mkdir "$1"; cd "$1"
export GIT_AUTHOR_NAME=Demo GIT_AUTHOR_EMAIL=demo@example.test GIT_COMMITTER_NAME=Demo GIT_COMMITTER_EMAIL=demo@example.test
export GIT_CONFIG_GLOBAL=/dev/null

git init -q --bare -b main origin.git
git init -q -b main shop
cd shop
git remote add origin ../origin.git

# commit NAME DAYS_AGO
commit() {
  local when; when="$(date -d "$2 days ago" +%s) +0000"
  echo "$1" > "$1"; git add .
  GIT_AUTHOR_DATE="$when" GIT_COMMITTER_DATE="$when" git commit -qm "$1"
}
# branch NAME DAYS_AGO [local]
branch() {
  git switch -qc "$1" main; commit "${1//\//-}" "$2"
  [ -n "${3:-}" ] || git push -qu origin "$1"
  git switch -q main
}

commit base 200
git push -qu origin main
git branch develop; git push -qu origin develop
branch feature/login 40;    branch feature/cart 95;      branch fix/typo 10
branch feature/search 3;    branch experiment-ai 120 local; branch feature/wishlist 70
branch fix/header 65;       branch feature/payments 1;   branch feature/reviews 6 local
branch chore/deps 22;       branch old/redesign 160;     branch fix/checkout 15
branch feature/coupons 33;  branch spike/graphql 88 local

for name in feature/login fix/typo chore/deps fix/checkout; do git merge -q --no-ff -m "Merge $name" "$name"; done
for name in feature/cart feature/coupons; do git merge -q --squash "$name" > /dev/null; git commit -qm "$name (#2)"; done
git push -q
git -C ../origin.git branch -qD fix/header feature/cart

# A conflict: both sides change the same lines.
printf 'title = Shop\ncolor = blue\n' > config.ini; git add .; git commit -qm "Add config"; git push -q
git switch -qc feature/dark-mode; printf 'title = Shop\ncolor = black\n' > config.ini; git commit -qam "Dark mode"
git push -qu origin feature/dark-mode; git switch -q main
printf 'title = My Shop\ncolor = green\n' > config.ini; git commit -qam "New brand colour"; git push -q

# A branch that differs from its own remote copy.
git switch -qc feature/profile; echo one > profile; git add .; git commit -qm "Profile page"
git push -qu origin feature/profile; git commit -q --amend -m "Profile page, reworded"; git switch -q main

git tag v1.0 main~3; git tag v1.1
git worktree add -q ../hotfix -b hotfix/cart
git worktree add -q ../old-build -b chore/build; rm -rf ../old-build
echo note > todo.txt
