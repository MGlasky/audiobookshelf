# OD-14 Wave 2 — iPhone Shortcut Installation

Three shortcuts wire Siri into the second brain:

| Shortcut | Siri phrase | What it does |
|---|---|---|
| **Capture Thought** | "Hey Siri, capture a thought" | Dictates text → POSTs to `/capture` → durable-work intake → Obvious task |
| **Voice Memo to Brain** | "Hey Siri, remember this" | Records audio → transcribes on-device → transcript lands in the watched root (or audio parked if transcription fails) |
| **Ask Blobert** | "Hey Siri, ask Blobert" | Dictates a question → Blobert recall model → spoken answer, saved in Open WebUI history |

## Install

### 1. Import the shortcuts on the iPhone

Import the signed `.shortcut` files from the iCloud share links (produced at
signing time — see "Signing" below). Unsigned `.plist` definitions in this
directory are the source of truth; iOS only imports signed files.

### 2. Paste your token (once per shortcut)

Each shortcut has a **Text action** near the top holding a placeholder:

- `Capture Thought` and `Voice Memo to Brain`: replace
  `PASTE_YOUR_CAPTURE_TOKEN_HERE` with the capture bearer token
  (`CAPTURE_BEARER_TOKEN` from `deposit-shim.env` on Minas Morgul).
- `Ask Blobert`: replace `PASTE_YOUR_BLOBERT_API_KEY_HERE` with the
  recall-only Open WebUI API key (`sk-…`, stored on Minas Morgul at
  `~/blobert-recall-apikey.txt`).

The token value lives only on the phone — never in this repo, never in the
shortcut definitions.

### 3. Assign Siri phrases

Shortcuts → (i) on each shortcut → **Add to Siri** → say the phrase from the
table above. Requires the phone on the tailnet (Tailscale on iOS).

## Endpoints (current)

The shortcuts target the live tailnet-IP binds from W1:

- `/capture`: `http://100.124.100.55:9001/capture`
- Open WebUI: `http://100.124.100.55:8080/api/chat/completions`

After Mike's pending sudo step
(`sudo tailscale serve --bg --https=8447 http://127.0.0.1:9001` on Minas
Morgul), the capture URL can be swapped to
`https://minas-morgul.tailb0bb5d.ts.net:8447/capture` — edit the **Capture
URL** text action in each shortcut. The Open WebUI port has no serve entry;
if one is added later, swap its URL the same way.

## Signing (produces the iCloud share links)

`shortcuts sign` rejects inputs whose extension is `.plist` ("The file
couldn't be opened because it isn't in the correct format") — the definition
must first be copied to a binary plist named `*.shortcut`. On any Mac signed
into an Apple ID (in the repo checkout):

```bash
cd apple-capture/shortcuts
for name in capture-thought voice-memo-to-brain ask-blobert; do
  # sign requires the *.shortcut extension: convert, then sign in place
  xcrun plutil -convert binary1 "$name.plist" -o "$name.shortcut"
  shortcuts sign --mode=people-who-know-me \
    -i "$name.shortcut" -o "$name.signed.shortcut"
done
```

Share each signed file via iCloud Drive (or AirDrop it to the iPhone
directly). Import → paste token → assign Siri phrase.

## Regenerating the definitions

`generate_shortcuts.py` is the source of truth. Edit it, then:

```bash
python3 generate_shortcuts.py
```

The structural lint (UUID/output-name consistency, attachment ranges,
control-flow balance) runs in PR CI notes; re-run it after any edit.
