# Source right before launching claude in a scheduled job or any headless run:
# points it at the Claude subscription claude_accounts.py picks. Leaves the
# machine's /login in place if it picks nothing (no accounts.json).
#
#     source /path/to/this/repo/claude-account-env.sh
#     claude -p "..."
#
# Paths come from this file's own location, so it works wherever the repo lives.
if [ -n "${BASH_SOURCE:-}" ]; then
  _cae_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
elif [ -n "${ZSH_VERSION:-}" ]; then
  eval '_cae_dir="${${(%):-%x}:A:h}"'
else
  _cae_dir="$(cd "$(dirname "$0")" && pwd)"
fi
# claude_accounts.py needs only the standard library; the venv is just the
# python most likely to be there under launchd's short PATH.
_cae_py="$_cae_dir/venv/bin/python"
[ -x "$_cae_py" ] || _cae_py="python3"
_cae_tok="$("$_cae_py" "$_cae_dir/claude_accounts.py" token 2>/dev/null)"
[ -n "$_cae_tok" ] && export CLAUDE_CODE_OAUTH_TOKEN="$_cae_tok"
unset _cae_dir _cae_py _cae_tok
