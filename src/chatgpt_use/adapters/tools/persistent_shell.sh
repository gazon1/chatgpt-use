# The persistent shell's wrapper.
#
# It is STATIC: no path, no value and nothing else is interpolated into this
# file. The two dynamic things it needs arrive as DATA:
#
#   - the state directory, in the reserved environment variable
#     CHATGPT_USE_SHELL_STATE_DIR;
#   - the command, in the first positional parameter.
#
# The shell is still a FRESH PROCESS per command: the state is two files
# under the state directory, restored before the command and saved after it.
# There is no daemon and no long-lived shell.
#
# The state files hold the exported environment, which carries the secrets
# the shell inherited, so they are written with a umask that leaves nobody
# but the owner able to read them.
#
# The wrapper's own variables are READ-ONLY, and their names are reserved:
# a command that assigns to one of them cannot redirect the state, and the
# assignment fails instead (the shell stops, and the state is left as it was).

# The state directory, taken from the transport variable and kept OUT of the
# environment: the command must not see it, and it must not become a user
# export when the environment is saved.
readonly __cgu_shell_state="${CHATGPT_USE_SHELL_STATE_DIR:-}"
unset CHATGPT_USE_SHELL_STATE_DIR

# The command, from the first positional parameter. `set --` clears the
# positional parameters afterwards, so the command sees the same empty
# parameters a one-shot shell sees.
readonly __cgu_shell_command="$1"
set --

# Restore the saved state: the working directory, then the exported
# environment. A state directory that is gone is not an error: the command
# simply starts from the workspace.
if [ -n "$__cgu_shell_state" ] && [ -d "$__cgu_shell_state" ]; then
    readonly __cgu_shell_cwd="$(cat "$__cgu_shell_state/cwd" 2>/dev/null)"
    if [ -n "$__cgu_shell_cwd" ] && [ -d "$__cgu_shell_cwd" ]; then
        cd "$__cgu_shell_cwd"
    fi
    if [ -f "$__cgu_shell_state/env" ]; then
        . "$__cgu_shell_state/env" 2>/dev/null
    fi
fi

# The saved environment may carry the transport variable in from a session
# that exported it. That is the USER's value, so it is kept aside and put
# back after the command; the internal one never reaches the command.
readonly __cgu_shell_user_state="${CHATGPT_USE_SHELL_STATE_DIR:-}"
unset CHATGPT_USE_SHELL_STATE_DIR

# The command is shell code by contract - that is what the bash tool is -
# and it runs in THIS shell, so a `cd` or an `export` it makes is the state
# that is saved below.
eval "$__cgu_shell_command"
readonly __cgu_shell_rc="$?"

if [ -n "$__cgu_shell_user_state" ]; then
    export CHATGPT_USE_SHELL_STATE_DIR="$__cgu_shell_user_state"
fi

# Save the state. The files are owner-only: the environment holds the
# secrets the shell inherited.
if [ -n "$__cgu_shell_state" ]; then
    ( umask 077; pwd > "$__cgu_shell_state/cwd" 2>/dev/null )
    ( umask 077; export -p > "$__cgu_shell_state/env" 2>/dev/null )
fi

exit $__cgu_shell_rc
