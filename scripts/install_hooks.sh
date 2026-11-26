#!/usr/bin/env bash
# Install Tropelex's tracked git hooks into the current repository.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel)"
hooks_dir="$repo_root/.githooks"

if [ ! -d "$hooks_dir" ]; then
  echo "❌ .githooks/ not found in $repo_root" >&2
  exit 1
fi

for hook in pre-commit post-commit pre-push post-merge; do
  if [ ! -f "$hooks_dir/$hook" ]; then
    echo "❌ Missing hook: $hooks_dir/$hook" >&2
    exit 1
  fi
done

chmod +x "$hooks_dir"/pre-commit "$hooks_dir"/post-commit "$hooks_dir"/pre-push "$hooks_dir"/post-merge
git -C "$repo_root" config core.hooksPath .githooks

echo "✅ Installed Tropelex git hooks from .githooks/"
echo "   core.hooksPath = $(git -C "$repo_root" config --get core.hooksPath)"
