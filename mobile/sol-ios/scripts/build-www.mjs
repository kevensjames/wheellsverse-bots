// Builds www/ for Capacitor from the member web app in frontend/sol.
//
// The web app has no build step and uses absolute /sol/... paths, so it is
// copied to www/sol/ unchanged except for three things:
//   1. the API address (SOL_API_URL) replaces the one written in the web files;
//   2. links to the clean URLs /sol/ and /sol/app point at the .html files,
//      because the app has no web server to resolve clean URLs;
//   3. native/sol-native.js is added to the sign-in page and the app page.
// The web source in frontend/sol is never changed.
//
// Usage: SOL_API_URL=<base URL of the sol-api to use> node scripts/build-www.mjs
import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '..');
const source = resolve(root, '../../frontend/sol');
const out = join(root, 'www');

function fail(message) {
  console.error('build-www: ' + message);
  process.exit(1);
}

const apiUrl = (process.env.SOL_API_URL || '').trim().replace(/\/+$/, '');
if (!apiUrl) fail('set SOL_API_URL to the API this build should talk to (there is no default).');
let apiHost;
try {
  const parsed = new URL(apiUrl);
  if (parsed.protocol !== 'https:') fail('SOL_API_URL must start with https://');
  apiHost = parsed.hostname;
} catch {
  fail('SOL_API_URL is not a valid address: ' + apiUrl);
}
const looksLikeProduction = apiHost.includes('production') || apiHost === 'wheellsverse.com' || apiHost.endsWith('.wheellsverse.com');
if (looksLikeProduction && process.env.SOL_CONFIRM_PRODUCTION !== 'yes') {
  fail('that is a production API. The operator adds SOL_CONFIRM_PRODUCTION=yes on purpose to build against it.');
}
if (!existsSync(join(source, 'app.html'))) fail('cannot find the web app at ' + source);

// Replace exactly `count` occurrences, or stop: a silent miss would ship a
// build that talks to the wrong API or cannot find its own pages.
function replaceExactly(text, find, replacement, count, file) {
  const parts = text.split(find);
  if (parts.length - 1 !== count) {
    fail(`${file}: expected ${count} of ${JSON.stringify(find)}, found ${parts.length - 1}. The web app changed; update this script.`);
  }
  return parts.join(replacement);
}

function edit(relative, change) {
  const file = join(out, 'sol', relative);
  writeFileSync(file, change(readFileSync(file, 'utf8'), relative));
}

rmSync(out, { recursive: true, force: true });
mkdirSync(out, { recursive: true });
// Staff pages stay on the web, and so does the page that an e-mailed reset link opens.
const skipped = new Set(['admin.html', 'styleguide.html', 'reset-password.html']);
cpSync(source, join(out, 'sol'), {
  recursive: true,
  filter: (path) => !skipped.has(path.slice(source.length + 1)),
});
// The sign-in page links to these two pages of the main site.
for (const page of ['privacy.html', 'terms.html']) {
  const from = resolve(source, '..', page);
  if (!existsSync(from)) fail('cannot find ' + from + ' (linked from the sign-in page).');
  cpSync(from, join(out, page));
}
mkdirSync(join(out, 'native'), { recursive: true });
cpSync(join(root, 'native', 'sol-native.js'), join(out, 'native', 'sol-native.js'));

const API_LINE = "const API = 'https://sol-api-production.up.railway.app';";
const apiLine = `const API = ${JSON.stringify(apiUrl)};`;
const nativeTag = '<script src="/native/sol-native.js"></script>\n</body>';
const toSignIn = "window.location.href = '/sol/'";
const signInFile = "window.location.href = '/sol/index.html'";

edit('index.html', (text, f) => {
  text = replaceExactly(text, API_LINE, apiLine, 1, f);
  text = replaceExactly(text, "window.location.href = '/sol/app'", "window.location.href = '/sol/app.html'", 1, f);
  return replaceExactly(text, '</body>', nativeTag, 1, f);
});
edit('app.html', (text, f) => replaceExactly(text, '</body>', nativeTag, 1, f));
edit('app/core/state.js', (text, f) => {
  text = replaceExactly(text, API_LINE, apiLine, 1, f);
  return replaceExactly(text, toSignIn, signInFile, 1, f);
});
edit('app/core/router.js', (text, f) => replaceExactly(text, toSignIn, signInFile, 2, f));
edit('app/core/api.js', (text, f) => replaceExactly(text, toSignIn, signInFile, 1, f));

// The app opens here. Anything that still asks for a clean URL lands here too.
writeFileSync(join(out, 'index.html'), `<!doctype html>
<meta charset="utf-8">
<title>MySol</title>
<script>
  var p = location.pathname.replace(/\\/+$/, '');
  location.replace((p === '/sol/app' ? '/sol/app.html' : '/sol/index.html') + location.search + location.hash);
</script>
`);

console.log(`build-www: wrote ${out} for ${apiUrl}`);
