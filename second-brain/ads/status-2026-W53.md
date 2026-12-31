# FB Ads A/B analyzer — status note, 2026-W53 (run 2026-12-31)

Job 2 of the scheduled FB Analytics + Ads A/B routine could not run again this week — same blocker as 2026-W49, 2026-W51 and 2026-W52, now unresolved across **four** runs of this routine (and this routine itself skipped a W50 run on 2026-12-10, so the actual gap in attempts is at least five weekly cycles).

## What's missing (unchanged since 2026-W49)

1. **`second-brain/ads/active-tests.md` still does not exist.** Re-searched this repo (`afrishield-knowledge`) and the main `afrishield-prime-` repo for the filename and for the `AB-<slug>-vA`/`AB-<slug>-vB` naming pattern — no matches anywhere except this routine's own prior status notes. Step 1 of this job ("read active-tests.md") and step 3 (group ad-sets by `AB-<slug>` pair) still have nothing to key off.
2. **`second-brain/ads/README.md` (winner-criteria doc) still does not exist.** Winner-criteria logic, reproduced again from the routine's own instructions so it stays on record:
   - CPR wins if >20% cheaper **and** ≥100 results per variant.
   - Else: CTR wins.
   - Else: engagement rate wins.
   - If neither variant has enough data: verdict = "insufficient — extend test".
3. **Metricool still returns no Meta Ads data** for the connected ad account (`act_988823774641830`, confirmed connected via `getBrandSettings`). Checked the last-14-days window (2026-12-17 → 2026-12-31):
   - The ad-group-level `ads` connector (fields `FADE01`–`FADE16`, which includes `adGroupId`/`adgroupName` — the connector this routine would need for ad-set-level spend/clicks/impressions/reach) returned **`rowCount: 0`** again — literally no ad-group rows at all.
   - The account-level `metaAds` `evolution` connector (`FAEV01` impressions, `FAEV02` reach, `FAEV04` spend, `FAEV05` clicks) returned `0.0` on every metric for every one of the 14 days in range.
   - This matches the routine's own fallback: *"Metricool ads coverage limited — Ben must pull manually from Meta Ads Manager."*

## This is now the fifth time this exact gap has been logged

- 2026-09-18: a prior automated run flagged a missing ops vault (no `weekly-review-template.md` etc.).
- 2026-12-03 (`status-2026-W49.md`): this same routine flagged the missing `active-tests.md`/`README.md` and zero Metricool ads data.
- 2026-12-17 (`status-2026-W51.md`): identical gap, still open, two-plus weeks later.
- 2026-12-24 (`status-2026-W52.md`): identical gap, still open, three-plus weeks later.
- 2026-12-31 (this note): identical gap, still open, **four-plus weeks later**. No action appears to have been taken on either the missing files or the Metricool connector since the first flag four weeks ago.

## What Ben should do

- Confirm whether any A/B tests are actually running in Meta Ads Manager right now. If yes: create `second-brain/ads/active-tests.md` (one line per test, `AB-<slug>-vA` / `AB-<slug>-vB` ad-set names) and `second-brain/ads/README.md` (winner-criteria doc, text above), or tell this routine where that list already lives.
- Separately from the ads gap: the Metricool Meta Ads connector for `act_988823774641830` has now returned zero rows for at least four weeks running, with literally zero ad-group rows (not just zero-valued ones). This looks less like "no active campaigns" and more like a broken or disconnected ads connector — worth checking directly in Meta Ads Manager and in Metricool's own connection settings for this ad account.
- No ad data, so there is nothing to flag as a winner/loser this week. This is **not** a "no tests are running" conclusion — it's "the routine still has no way to see any tests that might be running." Treat as unknown, not as zero.
- Given this is now the fourth consecutive flag with no visible fix, and it tracks with the FB/IG content calendar also being dark for ~43 days (see `fb-weekly-2026-W53.md`), consider whether both halves of this routine should be paused until the underlying setup (content calendar restart, Metricool ads connector, `active-tests.md`/`README.md`) is actually addressed — otherwise it keeps producing the same empty status note indefinitely.
