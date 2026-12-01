#!/bin/sh

set -eu

repository_root=$(git rev-parse --show-toplevel)
git -C "$repository_root" config --local core.hooksPath .githooks
printf 'Установлены проверки AELEV Media Engine перед коммитом и пушем.\n'
