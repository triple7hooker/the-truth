# The Truth — AI-led Bible Study App (v1, local)

**Tagline:** "Thy word is truth. — John 17:17 KJV" / "Tu palabra es verdad. — Juan 17:17"

An AI-led Bible study app built on Randy Payne's rules:

- **All info comes ONLY from the KJV Bible text and Strong's Concordance data**,
  stored locally in `data/`. Verses are quoted from those files, never typed
  from memory.
- **Bilingual from the start** — full English + Spanish UI and content
  (Spanish Bible text: Reina-Valera 1909, public domain), with a language
  toggle in the header.
- **Plain layman's teaching voice** — so plain a kid could understand it.
- **Finished studies, no rabbit holes** — tapping any word in the reader opens
  one complete word-study card: original Greek/Hebrew/Aramaic word,
  transliteration, plain meaning, and up to 8 other key verses with that word.
- **Pricing is plain:** the Bible is free; the unlimited study guide is
  **$9.99/month or $99/year**.

## What's in v1

- Home page with Randy's logo, book index, search, word-study box, pricing.
- Bible reader (book/chapter, prev/next, book picker) — KJV and RV1909.
- Every word in both Bibles is **Strong's-tagged**: tap a word → its study card.
- Search by keyword or by reference (e.g. `John 3:16`, `Juan 3:16`).
- Word lookup by typing a word (English or Spanish).
- **Ask the Study Guide** (`/ask`): retrieves the verses that speak to the
  question from the local data. With an `OPENAI_API_KEY` set, the AI assembles
  the final answer under strict rules (documented in `app.py`:
  `GUIDE_SYSTEM_PROMPT` — only the retrieved verses and Strong's entries may be
  used, quoted word-for-word with references, plain words, never invent).
  **Without a key it never makes up an answer** — it shows the verses with a
  plain note that the guide is being connected.
- Footer disclaimer (EN + ES) and the public support email
  **thestandardgloryshop@gmail.com** (Randy's login email is never displayed).

## Run it

```bash
cd ~/workspace/the-truth
./venv/bin/python app.py            # http://127.0.0.1:5057
```

Or from scratch:

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt   # just Flask
./venv/bin/python app.py
```

## Environment variables

| Variable | Purpose |
|---|---|
| `OPENAI_API_KEY` | Turns on the live AI study guide on `/ask` |
| `OPENAI_MODEL` | Optional, default `gpt-4o-mini` |
| `THETRUTH_STRIPE_LINK_MONTHLY` | Stripe payment link for $9.99/mo — when set, the home page shows a real Join button |
| `THETRUTH_STRIPE_LINK_ANNUAL` | Stripe payment link for $99/yr — same |
| `PORT` | Optional, default `5057` |

If the Stripe variables are unset, the pricing spot shows a "Subscriptions
open soon" note instead of buttons.

## Data — sources and licenses

All data lives in `data/` (raw downloads in `data/raw/`). Rebuild any time
with `./venv/bin/python build_data.py` (the tagged KJV chapters are fetched
once by `download_kjv_tagged.py`).

| Data | Source | License |
|---|---|---|
| KJV text with Strong's tags | bolls.life API (KJV) | KJV text public domain |
| KJV plain text (book names + cross-check) | thiagobodruk/bible (GitHub) | Public domain text |
| Reina-Valera 1909 with Strong's tags | eBible.org (`spaRV1909` USFM) | Public domain |
| Strong's Greek + Hebrew dictionaries | openscriptures/strongs (GitHub) | CC BY-SA (attribution in footer) |

Verified by spot-check: John 1:1 in both languages matches word-for-word,
"Word/Verbo" carries G3056 in both, G26 = ἀγάπη (agápē) "love", and both
Bibles total 66 books / 1,189 chapters / 31,102 verses. One data fix is
documented in `build_data.py`: bolls appends the Greek *Additions to Esther*
as Esther 10:4–13; those verses are not in the KJV canon and are excluded.

## What remains (Randy's steps — not done by the app build)

1. **Domain name** — buy at Porkbun (his usual pattern, ~$12/yr).
2. **OpenAI API key** — entered securely as the `OPENAI_API_KEY` environment
   variable on the host; this switches the study guide fully on.
3. **Stripe** — create the $9.99/mo and $99/yr payment links in the existing
   Stripe account and set `THETRUTH_STRIPE_LINK_MONTHLY` /
   `THETRUTH_STRIPE_LINK_ANNUAL`. Subscriptions are live from day one on the
   web; Apple/Google store fees only come later, out of earnings, if native
   apps are published.
4. **Hosting** — deploy like his other sites (Render + GitHub, same pattern as
   fixmymerch.com / fixmycover.com). Set the env vars above there.
5. Later, if wanted: user accounts to gate the unlimited guide, native app
   wrappers, and the RVR1960 license conversation for a more modern Spanish
   text (RV1909 is the free, public-domain start).
