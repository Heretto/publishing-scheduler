/**
 * Bundle filename templates for deliveries. Mirrors backend/services/bundle_filename.py:
 * the server is authoritative and re-validates, this only drives the form's hint and preview.
 */

export interface FilenameToken { name: string; description: string; example: string; }

export const BUNDLE_FILENAME_TOKENS: FilenameToken[] = [
  { name: 'document',  description: 'Map name, without the file extension', example: 'MyMap' },
  { name: 'ditaval',   description: 'DITAVAL file name, without the extension', example: 'MyDitaval' },
  { name: 'schedule',  description: 'Schedule name', example: 'Weekly_Publish' },
  { name: 'scenario',  description: 'Publishing scenario name', example: 'HTML5' },
  { name: 'locale',    description: "Locale, or 'source'", example: 'source' },
  { name: 'date',      description: 'UTC date, YYYYMMDD', example: '20261130' },
  { name: 'timestamp', description: 'UTC date and time, YYYYMMDDThhmmssZ', example: '20261130T201349Z' },
  { name: 'job_id',    description: 'First 8 characters of the job id', example: 'a1b2c3d4' },
];

const TOKEN_RE = /\{([^{}]*)\}/g;
const UNSAFE_RE = /[^\p{L}\p{N}\p{M}_.\-]/gu;
const MAX_LENGTH = 200;

/** Unsupported `{token}` names in *template*, once each, in order of appearance. */
export function unknownTokens(template: string): string[] {
  const known = new Set(BUNDLE_FILENAME_TOKENS.map(t => t.name));
  const seen: string[] = [];
  for (const m of (template ?? '').matchAll(TOKEN_RE)) {
    if (!known.has(m[1]) && !seen.includes(m[1])) seen.push(m[1]);
  }
  return seen;
}

/** An error message for an unusable template, or null when it is fine (or empty). */
export function templateError(template: string): string | null {
  const bad = unknownTokens(template);
  if (bad.length) return `Unknown token${bad.length > 1 ? 's' : ''}: ${bad.map(b => `{${b}}`).join(', ')}`;
  const leftover = (template ?? '').replace(TOKEN_RE, '');
  if (leftover.includes('{') || leftover.includes('}')) return "Unmatched '{' or '}'";
  return null;
}

/** What the delivered file would be called, using example values. Empty if the template is unusable. */
export function previewBundleFilename(template: string): string {
  const t = (template ?? '').trim();
  if (!t || templateError(t)) return '';
  const examples = new Map(BUNDLE_FILENAME_TOKENS.map(x => [x.name, x.example]));
  const clean = (s: string) => s.replace(UNSAFE_RE, '_');
  let out = '';
  let pos = 0;
  for (const m of t.matchAll(TOKEN_RE)) {
    out += clean(t.slice(pos, m.index)) + clean(examples.get(m[1]) ?? '');
    pos = (m.index ?? 0) + m[0].length;
  }
  out += clean(t.slice(pos));
  out = out.replace(/\.zip$/i, '').replaceAll('..', '_').replace(/^\.+/, '').slice(0, MAX_LENGTH - 4);
  return out.replace(/^[_\-.]+$/, '') ? `${out}.zip` : '';
}

/**
 * A heads-up when the template can make different maps share one name. Only `{document}`
 * differs between the maps of a schedule, so without it each delivery overwrites the last.
 */
export function collisionWarning(template: string): string | null {
  const t = (template ?? '').trim();
  if (!t || templateError(t)) return null;
  return /\{document\}/.test(t)
    ? null
    : 'Without {document}, every map in this schedule is delivered under the same name and each one overwrites the previous.';
}
