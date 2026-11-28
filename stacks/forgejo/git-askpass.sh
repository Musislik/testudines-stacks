#!/bin/sh
case "$1" in
  *Username*) printf '%s\n' "${SYNC_GIT_USERNAME:-x-access-token}" ;;
  *Password*) printf '%s\n' "${SYNC_GIT_TOKEN:-}" ;;
esac
