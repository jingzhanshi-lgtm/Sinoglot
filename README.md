# Sinoglot

Simplified Chinese localization for Decky plugins, straight from the Quick Access Menu.

**Sinoglot** = *Sino* (Chinese) + *-glot* (speaker of a language). The name says what it does:
it makes the Decky plugins you already have speak Chinese.

面板中文名：**插件汉化**。图标一个字「汉」。

## What it does

1. Scans `/home/deck/homebrew/plugins` every time the panel opens and lists **every installed plugin**
   with one of three states: already Chinese, localized by Sinoglot, or not localized yet.
2. Tap **汉化 (Localize)** at the bottom, tick the plugins you want, confirm — the zh-CN strings are
   injected into each plugin's `dist/index.js` right away.
3. Newly installed plugins appear in the list automatically. If a dictionary exists for them, they can be
   localized immediately; if not, Sinoglot drafts one from the strings it finds in their bundle.

Extra panels: TM (translation memory) status, backup / restore, extracted dictionary drafts, and a log of
the last run.

## How localization works

Each target plugin gets its strings replaced **in place** inside its own `dist/index.js`:

| Plugin shape | Strategy |
| --- | --- |
| Bundle ships a `var zhCn = {...}` table | that table is replaced |
| Bundle ships a separate locale file (`i18n/zh.json`) | the file is written and registered in its language map |
| Anything else | string literals are scanned and replaced using the dictionary, guarded by context checks |

Before the first write, the original bundle is copied to
`~/homebrew/data/Sinoglot/backup/` so it can be restored later (single plugin or all of them).
Injection is idempotent — running it twice does not double-patch.

Dictionaries live in `i18n/`:

- `manifest.json` — which dictionary belongs to which plugin
- `common.json` — cross-plugin UI words (Save / Cancel / Retry …)
- `lit-*.json`, `*-zhCn.json` — per-plugin tables
- `user/<plugin-dir>.json` — dictionaries built or edited locally

To localize a plugin that is not covered yet, add a dictionary file and reload the panel; no code change
and no fixed target list is involved.

## Why the `root` flag

`/home/deck/homebrew/plugins` is owned by root, so an unprivileged backend cannot write the patched
bundles. Sinoglot only touches files under that path and under its own data directory
(`~/homebrew/data/Sinoglot`); it does not run shell commands on your behalf and makes no network requests.

## Build

```bash
npm run build     # node scripts/build.mjs
```

The frontend is hand-written against the React and DFL instances that Decky Loader injects into the QAM —
there are no npm dependencies, so the build is a copy plus a `node --check` syntax gate. The result is
`dist/index.js`, which is what the Loader actually loads.

## Install

- From the Decky plugin store once approved, or
- manually: copy this folder to `/home/deck/homebrew/plugins/Sinoglot` and restart the Loader.

Reload the Loader (or toggle the plugin off and on) after installing so the backend picks up the new files.

## Migrating from DeckyL10n

This plugin was previously named `DeckyL10n`. On first start it copies the old runtime state
(`tm.json`, `settings.json`, `backfill.json`, snapshots, bundle backups) from `~/homebrew/data/DeckyL10n`
into `~/homebrew/data/Sinoglot`, and leaves the old directory untouched.

## License

MIT — see [LICENSE](LICENSE).
