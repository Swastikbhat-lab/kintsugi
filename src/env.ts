import { readFileSync, existsSync } from 'node:fs';
import { resolve } from 'node:path';

/**
 * Load KEY=VALUE pairs from `<sourceRoot>/.env` into `process.env`.
 *
 * The only secrets the loop needs are `ANTHROPIC_API_KEY` (the model seam)
 * and the `LANGFUSE_*` keys (tracing), and pulling in a dotenv dependency
 * for two variables is weight the engines do not need — so this is a tiny
 * parser with the behaviour that matters:
 *
 * - existing environment variables win (`.env` never overrides the shell)
 * - `export KEY=...` and quoted values are accepted
 * - comments (`#`) and blank lines are skipped
 * - a broken `.env` degrades silently; the loop then runs rules-only
 */
export function loadDotEnv(sourceRoot: string): void {
  const path = resolve(sourceRoot, '.env');
  if (!existsSync(path)) return;
  let text: string;
  try {
    text = readFileSync(path, 'utf8');
  } catch {
    return;
  }
  for (const raw of text.split(/\r?\n/)) {
    let line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    if (line.startsWith('export ')) line = line.slice('export '.length).trimStart();
    const eq = line.indexOf('=');
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    let value = line.slice(eq + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    } else {
      const hash = value.indexOf(' #');
      if (hash >= 0) value = value.slice(0, hash).trim();
    }
    if (key && !(key in process.env)) process.env[key] = value;
  }
}
