// Resolve a ChatGPT access token via Pi's documented, non-refreshing auth check.
// Never run the credential-bearing CLI on an inherited terminal or expose its stderr.
import { execFile } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const execute = promisify(execFile);
const cli = fileURLToPath(new URL('../packages/coding-agent/dist/cli.js', import.meta.url));

export function fromCheck(output) {
  const check = JSON.parse(output);
  if (check.provider !== 'openai-codex' || check.status !== 'ready' || check.authType !== 'oauth'
      || typeof check.credentials !== 'string' || !check.credentials) return undefined;
  return { source: 'OAuth', auth: { apiKey: check.credentials } };
}

export const piReader = {
  async getAuth(provider, { signal }) {
    if (provider !== 'openai-codex') return undefined;
    try {
      const { stdout } = await execute(process.execPath,
        [cli, 'auth', 'check', '--no-refresh', '--provider', 'openai-codex', '--credentials', '--json', '--offline'],
        { signal, timeout: 12000, maxBuffer: 65536, env: { HOME: process.env.HOME, PATH: process.env.PATH,
          PI_OFFLINE: '1', PI_SKIP_VERSION_CHECK: '1', DO_NOT_TRACK: '1' } });
      return fromCheck(stdout);
    } catch {
      // execFile errors can contain stdout. Do not retain or rethrow them.
      return undefined;
    }
  }
};
