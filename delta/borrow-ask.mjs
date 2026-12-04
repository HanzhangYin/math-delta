// Only for read-only Pi credential reuse. This command has no login operation.
import { createCodexClient } from './bridge/codex.mjs';
import { formatError, runBridge } from './bridge/protocol.mjs';
import { piReader } from './pi-readonly.mjs';

try {
  const client = createCodexClient(undefined, piReader);
  process.exitCode = await runBridge(['ask'], process, client);
} catch (error) {
  process.stderr.write(formatError(error));
  process.exitCode = 1;
}
