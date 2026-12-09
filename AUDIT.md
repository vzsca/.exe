# Repository Audit

Audit date: October 26, 2026  
Repository: `vzsca/.exe`  
Scope: README and language reference, parser/runtime behavior, access control, persistence, launch scripts, control panel, tests, and CI configuration.

## Executive summary

The repository documents a restricted Discord scripting language rather than Python. The README, language reference, privacy-policy template, terms template, launcher output, control-panel output, and built-in help have been converted to English. The language reference has been reconciled with the parser/runtime behavior checked during this audit.

This is a source-level maintenance audit, not a formal penetration test. Discord API behavior and permission outcomes still need validation in a private test server.

## Code-to-documentation comparison

| Area | Result |
|---|---|
| Typed variables and assignments | The parser supports the documented typed declarations and `set` assignments. |
| Safe expressions | Evaluation uses an explicit AST allowlist; arbitrary function calls and attribute access are rejected. |
| Dictionary literals | Dictionary literals, nested dictionaries, and indexing are supported by the parser and covered by regression tests. |
| Conditions | The block condition compares a variable with an expected value; an optional `else` is supported. `elif` is not implemented. |
| Loops | `repeat` and numeric `range` loops are bounded; range stop is exclusive. The implementation limits repeat/range length to 10 and nesting depth to four. |
| Input | Replies are plain text even when the declaration names `int`, `float`, `bool`, or an ID type. The reference now states that the declared initial value is ignored. |
| Discord actions | The documented action names and argument counts were compared with the parser registry and runtime handlers. Role/channel operations remain subject to Discord permissions and hierarchy. |
| Runtime limits | The configured runtime defaults to a 1,000-action budget and a 300-second timeout; scripts are capped at 8,000 characters. |
| Role mentions | The runtime restricts allowed mentions and only enables role mention resolution for supported f-string sends. User input is neutralized to prevent it from creating pings. |

## Findings

### Resolved — Unused event-handler API removed

The bot has no event registration or dispatch workflow, so the unused event-handler methods and table creation for new databases have been removed. Existing databases may retain the legacy table, but the current application does not read or write it. Event automation remains out of scope until an end-to-end design and tests are added.

### Low — Duplicate CI workflows

Both `.github/workflows/tests.yml` and `.github/workflows/python-tests.yml` ran pytest on pushes and pull requests. The latter also compiles Python modules before running tests, so the duplicate workflow added redundant CI work. The redundant `tests.yml` workflow has been removed; `python-tests.yml` remains.

### Low — Setup instructions and launcher environment disagreed

The README originally described a `.venv` directory, while the launch scripts and control panel expect a `venv` directory. The README now uses the same directory name as the launchers.

### Low — Unknown-instruction guidance suggested unsupported syntax

The parser's fallback error message suggested legacy forms such as `let` and compact calls even though the public syntax validator rejects them. The message now points users to the modern typed declarations, `@`-prefixed native calls, brace blocks, and `docu.md`.

## Security observations

- Script execution is restricted to the configured owner and whitelisted users.
- Destructive actions check the caller's and bot's effective permissions; member/role operations also check Discord role hierarchy where applicable.
- The parser evaluates expressions through a restricted AST evaluator rather than Python `eval` or `exec`.
- Script length, action count, loop expansion, input length, and execution time are bounded.
- The test suite uses mocked Discord objects. It cannot prove behavior against every live Discord permission configuration or API failure.

No claim of complete security or GDPR compliance is made by this audit. Operators should review the permission list and test the bot in a private server before production use.

## Follow-up fixes

The remediation merged through pull requests #2 and #3 addresses the identified source-level defects:

- Conditions depending on user input are deferred to runtime rather than compared against a parser placeholder.
- Native-call and alias normalization no longer rewrites text inside quoted strings.
- Expression AST depth, node count, integer magnitude, and non-finite float results are bounded.
- Server Members Intent is opt-in and documented consistently with the `@guilds_members()` feature.
- The Windows virtual-environment activation path matches the documented `venv` directory.
- Regression tests cover dynamic conditions, quoted-message normalization, expression resource bounds, and multiple actions inside `if`, `else`, and `repeat` blocks.
- Unused event-handler persistence methods and table creation for new databases have been removed.

## Validation status

GitHub Actions completed successfully for the test and compile workflow on both remediation pull requests. The suite includes regression tests for runtime-dependent conditions, quoted-string normalization, expression resource limits, optional Server Members Intent configuration, and multi-action `if`, `else`, and `repeat` blocks. Live Discord permissions and API behavior still need testing in a private server.

## Files reviewed or updated

- `README.md`
- `docu.md`
- `PRIVACY_POLICY.md`
- `TERMS_OF_USE.md`
- `src/exe_bot/language.py`
- `src/exe_bot/bot.py`
- `panel.py`
- `start_bot.bat`
- `start_bot.sh`
- `.github/workflows/python-tests.yml`


## Follow-up — typed Discord action results

The follow-up review found that only `create_role` returned a value to scripts. The runtime and parser now also support results from `create_channel` and `create_category`: channel IDs can be rendered as safe channel mentions in f-strings, and category IDs can be passed to channel-creation actions. These paths have parser regression tests. Nested direct calls to `@create_role(...)`, `@create_channel(...)`, and `@create_category(...)` inside send f-strings are now supported for quoted literal arguments. Typed assignments remain the recommended option when reusing the created object in later actions.


## Follow-up audit — December 9, 2026

This section records the security and reliability work merged after the October 26 review. It is a source-level review of the current `main` branch, not a penetration test.

### Runtime authorization and cancellation

- Script authorization is rechecked immediately before reserving an execution slot, closing the gap between command entry and execution after awaited work.
- Authorization is checked again at action boundaries. If whitelist access is revoked during a script, subsequent actions are blocked; an already-started remote action is allowed to settle.
- A user can still cancel their own running script after whitelist revocation. The cancel path is scoped to the caller's own task.
- Bot shutdown cancels tracked script tasks and waits for their cleanup before closing the database connection.
- Execution task/state tracking is released in the runtime cleanup path.

### Bounded input and execution

- Discord snowflake parsing rejects values outside the accepted 1–20 digit decimal representation before integer conversion.
- Storage validates Discord IDs as positive signed 64-bit SQLite integers and rejects booleans and non-integer values.
- The expression evaluator uses an AST allowlist and enforces limits on AST complexity, integer magnitude, non-finite floating-point results, collection sizes, and sequence concatenation/repetition.
- Parser validation caps nesting and expanded action counts, including nested loop expansion.
- Runtime configuration bounds script timeout, action count, and outbound message budget. Current defaults are 300 seconds, 1,000 actions, and 10 messages; message budget can be configured from 1 to 100.
- Script source is limited to 8,000 characters in persistence and command execution paths.

### Discord authorization and side effects

- Administrative actions check the actor's and bot's effective permissions, including channel overwrites for channel-scoped operations.
- Role/member operations enforce role hierarchy and prevent assigning the everyone role. Role grants are additionally checked against the actor's own permissions unless they are an administrator.
- Channel permission overwrites preserve inherited category ACLs and prevent non-administrators from granting permissions they do not possess.
- Member listing requires Manage Server or Administrator and is limited to 100 entries; channel/category listings filter by the actor's visibility.
- Interrupted remote requests and partial script failures are reported as potentially uncertain or already-applied side effects. Discord-side changes are not represented as transactionally reversible.

### SQLite durability and lifecycle

- The database uses a serialized, long-lived SQLite connection shared safely with worker threads.
- File-backed databases use WAL and synchronous FULL. On POSIX, the database file is created/restricted to owner-only permissions.
- Discord IDs are validated before SQLite binding; stored names and script sizes are validated at the storage boundary.
- Transaction failures, including cancellation-like `BaseException` paths, trigger rollback.
- Backup publication is serialized with shutdown, writes to a temporary file, and uses an atomic replacement path with durability/error handling.
- Database close is idempotent and rejects later operations.

### CI and release workflow

- The Python workflow compiles source and tests, and validates that the Noscape manifest matches the package version, bot ID, release repository, image name, required secret, and data volume.
- The container workflow builds without publishing on pull requests and smoke-tests the runtime UID, writable data volume, read-only application directory, and module imports.
- Publishing is restricted to version tags and checks the tag against both package and manifest versions before pushing to GHCR.
- PR #71 added shutdown-cancellation regression coverage and was merged after both Python and container workflows passed on the PR head. The post-merge Python workflow on `main` also passed. The container workflow is not configured to run on ordinary pushes to `main`, so no post-merge container run is claimed here.

### Remaining validation and limitations

- Mock-based tests do not replace testing against a private Discord server with real role hierarchies, channel overwrites, intents, and API failures.
- The container smoke test currently targets `linux/amd64`; other architectures are not validated by that workflow.
- Dependency declarations use compatible version ranges rather than a fully locked, hash-verified dependency set. Reproducible dependency resolution and automated dependency/security update policy remain potential improvements.
- No formal penetration test, external security review, or blanket security/GDPR compliance claim is implied by this audit.

### Files reviewed for this follow-up

- `src/exe_bot/bot.py`
- `src/exe_bot/storage.py`
- `src/exe_bot/language.py`
- `src/exe_bot/config.py`
- `pyproject.toml`
- `.github/workflows/python-tests.yml`
- `.github/workflows/container.yml`
