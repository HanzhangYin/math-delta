# Codex OAuth bridge

The bridge sends one text request to Codex using the operator's ChatGPT account. It does not start a coding agent or expose tools to the model. Run it on a trusted machine with an account and workspace authorized to use Codex. Do not expose the bridge as a public service.

This page documents the standalone `main.mjs` commands and Delta's `--auth private` mode. The default `./delta-math` research command instead uses the supported **non-refreshing** Pi credential reader described in [DELTA.md](../../DELTA.md#authentication-and-isolation). A failure in either mode does not activate the other mode.

## Set up this checkout

1. Use Node.js 22.19 or later on a Unix-like system.
2. From the clone root, build the root workspace (`npm ci --ignore-scripts`, `npm run hydrate:model-data`, `npm run build:offline`). The bridge resolves `@earendil-works/pi-ai` directly from the workspace build (`packages/ai/dist/index.js`); no separate `delta/bridge/node_modules/` install is used.
3. Run `node delta/bridge/main.mjs models` to list model IDs and supported efforts. This command does not use the network or require credentials. The catalog does not establish your account's entitlement to a model.
4. Run `node delta/bridge/main.mjs login` directly in your terminal. Choose browser login or device-code login. Use the OpenAI page to sign in to the intended account and workspace.
   - **Browser:** Open the displayed OpenAI URL. The bridge waits for a local callback on `127.0.0.1:1455`. Do not run other sign-ins on that port at the same time. Over SSH, create a local forward with `ssh -L 1455:127.0.0.1:1455 user@host`, then run `login` in that SSH session. Do not paste the redirect URL or authorization code.
   - **Device code:** Enable device-code login in your ChatGPT security settings or ask your workspace administrator to enable it. Open the displayed OpenAI page and enter the code there. Do not share the code or record the login terminal.
5. Run `npm test --prefix delta/bridge` for offline verification. The tests replace provider network calls and do not use any real credentials.

## Login and reuse

A browser already signed in to ChatGPT can reuse that browser session during authorization. The operator must still authorize this bridge. The bridge reuses and, when necessary, refreshes **only** its own OAuth grant. It does not load or modify the global Pi or Codex credential stores, browser cookies, OS keyrings, `models.json`, or other user configuration. It does not accept API keys, environment tokens, enterprise access tokens, or an alternate endpoint. Do not copy a global credential file into the bridge or use a symlink to share it.

The bridge stores the grant in `delta/bridge/.oauth/auth.json`. The directory is Git-ignored and must have mode `0700`. The credential file must have mode `0600` and one hard link. Both must be owned by the current user. Do not open, archive, sync, or share the credential store. To remove the bridge's local sign-in, stop all bridge processes and delete `delta/bridge/.oauth/`. Local deletion does not revoke the grant at OpenAI.

Pi refreshes an expiring grant under a local lock before it sends a request. If a process is killed during refresh or sign-in, it may leave `delta/bridge/.oauth/auth.lock`. After confirming that all bridge processes have stopped, remove that lock file. If refresh fails, run `login` again. A refresh that already started can finish after the request deadline so the bridge can save the rotated token.

The bridge uses Pi's [provider-owned OAuth flow](../../packages/ai/README.md#oauth-providers), not the separate `openai` provider or an OpenAI Platform API key. Pi's `--agent-dir` and Codex CLI's `CODEX_HOME` select profiles for those tools. Neither changes the bridge's credential path.

The [OpenAI Codex authentication guide](https://developers.openai.com/codex/auth) covers account access, device codes, and SSH callbacks. It describes shared credential caching for OpenAI's CLI and IDE extension, not a credential import contract for Pi. It recommends API keys for general programmatic use. This bridge is for operator-authorized local use, not unattended CI.

## Process protocol

Run `node delta/bridge/main.mjs <command>` from the clone root. Do not supply additional arguments.

| Command | Input | Success |
| --- | --- | --- |
| `models` | None | One JSON object: `{provider, models: [{id, name, efforts, maxTokens, contextWindow}]}`. |
| `login` | Interactive terminal only | No stdout. The terminal displays the sign-in steps. |
| `ask` | One UTF-8 JSON object on stdin, then EOF | One JSON object: `{text, usage}`. |

For `ask`, supply exactly these fields:

- `model`: A bare `id` from `models`, without a provider prefix.
- `effort`: One value from that model's `efforts` list. The bridge does not substitute a different effort. Pi translates the selected effort to Codex's reasoning setting.
- `prompt`: A non-empty string. The whole JSON request may use at most 8 MiB.
- `maxTokens`: An integer from `16` to the model's listed `maxTokens`. The limit covers generated text and reasoning tokens.
- `timeoutMs`: An integer from `1` to `2147483647`. The request deadline starts after the bridge reads and validates stdin. A caller can also set a subprocess deadline to bound startup and input time.

`usage` contains `input`, `output`, `cacheRead`, `cacheWrite`, `totalTokens`, and `reasoning` when reported. Pi reports cached input separately and includes reasoning tokens in `output`. These are token counts, not billing information. The bridge returns complete text only. It does not retry a request or return a partial answer.

Command failures exit with status `1`, empty stdout, and a fixed diagnostic of the form `codex-bridge: CODE: explanation` on stderr. For `INCOMPLETE` and multi-step worker `TIMEOUT`, stderr can also contain `usage:` token counts and (when applicable) a `steps:` line. The bridge does not include prompts, provider response bodies, or credentials in diagnostics. If Node cannot load the installed package, repeat the dependency setup before using the bridge.
