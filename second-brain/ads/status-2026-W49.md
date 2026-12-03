# FB Ads A/B analyzer — status note, 2026-W49 (run 2026-12-03)

Job 2 of the scheduled FB Analytics + Ads A/B routine could not run this week. Logging why, instead of fabricating a result, so this doesn't repeat silently next week.

## What's missing

1. **`second-brain/ads/active-tests.md` does not exist.** Searched this entire repo (`afrishield-knowledge`, the split-out home of what the routine's instructions call `00 Knowledge/`) and the main `afrishield-prime-` repo — no file by this name, and no `ads/` folder at all prior to this run. There is no list of which ad-set pairs (`AB-<slug>-vA` / `AB-<slug>-vB`) are currently under test, so step 3 of the job (group ad-sets into tests) has nothing to key off.
2. **`second-brain/ads/README.md` (winner criteria doc) does not exist either.** The winner-criteria logic is reproduced below from the routine's own instructions so it's on record for whenever `active-tests.md` does exist:
   - CPR wins if >20% cheaper **and** ≥100 results per variant.
   - Else: CTR wins.
   - Else: engagement rate wins.
   - If neither variant has enough data: verdict = "insufficient — extend test".
3. **Metricool returned no Meta Ads data at all** for the Facebook Ads account on this brand (`act_988823774641830`, confirmed connected via `getBrandSettings`) over 2026-11-20 → 2026-12-03, or over the full 2026-08-24 → 2026-12-03 window tested as a sanity check. `getAnalyticsDataByMetrics` on `metaAds`/`ads` returned zero rows either way — consistent with the routine's own fallback rule: *"Metricool ads coverage limited — Ben must pull manually from Meta Ads Manager."*

## This is also noted in the related commit from 2026-09-18

A prior automated run already flagged a "missing ops vault" (no `weekly-review-template.md` etc. in any AfriShield repo). This is the same gap, now specifically hitting the ads A/B job.

## What Ben should do

- Confirm whether any A/B tests are actually running in Meta Ads Manager right now. If yes: either create `second-brain/ads/active-tests.md` (one line per test, `AB-<slug>-vA` / `AB-<slug>-vB` ad-set names) or tell this routine where that list already lives so it stops looking for a file that was never created.
- Pull spend/impressions/clicks/results directly from Meta Ads Manager this week — Metricool isn't returning anything for this ad account, so there's no automated cross-check possible right now.
- No ad data, so there is nothing to flag as a winner/loser this week. This is **not** a "no tests are running" conclusion — it's "the routine has no way to see any tests that might be running." Treat as unknown, not as zero.
