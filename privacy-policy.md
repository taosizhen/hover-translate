# Privacy Policy — Hover Translate · 悬停翻译

_Last updated: 2026-10-26_

Hover Translate（"the extension", "we"）is a browser extension that translates
text on web pages. This policy explains what data the extension handles. The
short version: **the extension has no backend, no analytics, no ads, and the
developer never receives any of your data.** All translation requests go
directly from your browser to the translation service you use.

## 1. What the extension processes

| Data | Where it goes | When |
|---|---|---|
| The sentence / block of text you trigger translation on | The translation service currently in use (see §2) | Only when you hover-trigger or click translate, or run full-page translation |
| Your settings (target language, trigger mode, display mode, streaming preference) | Stored locally in your browser via `chrome.storage` | On change; never leaves your device (unless Chrome Sync is enabled by you) |
| Your own translation API key (optional) | Stored in `chrome.storage.sync`; sent only as an `Authorization` header to the API you configured | Only if you paste one in |
| Translated page content during full-page translation | Same as above | Only while you run full-page translation |

The extension does **not** collect browsing history, does **not** read pages in
the background, does **not** track you across websites, and does **not**
contain any analytics, advertising, or tracking code.

## 2. Third-party translation services

Translation is performed by one of the following, depending on your settings:

1. **MyMemory** (`api.mymemory.translated.net`) — used by default, no key
   required. Text you translate is sent there to be translated.
2. **Zhipu BigModel GLM-4-Flash** (`open.bigmodel.cn`) — used if you paste your
   own free API key. Your text and your API key are sent there.
3. **Google Translate public endpoint** (`translate.googleapis.com`) — fallback.

These services process the text you send under their own privacy policies.
We recommend reviewing them if you translate sensitive content.

## 3. Permissions and why

- `storage` — save your settings and (optionally) your own API key.
- `contextMenus` — add the right-click "translate selection" entry.
- `activeTab` / `scripting` — inject the hover UI and translations into the
  page you are viewing, when you interact with it.
- Host permissions (`http(s)://*/*`, `file:///*`) — the core feature is
  "translate whatever page you are reading", so the content script must be
  able to run on any page you open. Nothing is uploaded unless you trigger a
  translation.

## 4. Data retention

Nothing is stored on any server by us (we have none). Translations are cached
in memory / locally in the tab for the session to avoid duplicate requests,
and disappear when you close or reload the page.

## 5. Changes & contact

If this policy changes, the updated version will be published at the same URL
with a new date. Questions: contact the developer via the support email listed
on the Chrome Web Store listing.
