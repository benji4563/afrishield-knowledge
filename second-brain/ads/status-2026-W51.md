# FB Ads A/B analyzer — status note, 2026-W51 (run 2026-12-17)

Job 2 of the scheduled FB Analytics + Ads A/B routine could not run this week either — same blocker as 2026-W49, now unresolved across at least two runs of this routine (and this routine itself skipped a W50 run on 2026-12-10, so the actual gap in attempts may be larger).

## What's missing (unchanged since 2026-W49)

1. **`second-brain/ads/active-tests.md` still does not exist.** Re-searched this entire repo (`afrishield-knowledge`), the main `afrishield-prime-` repo, and `afrishield-evolving-second-brain` (the only other "second brain"-named repo on the account) — no file by this name anywhere, and no `AB-<slug>-vA`/`AB-<slug>-vB` naming pattern found in any file (`grep -rl "AB-"` across all three repos matches only last week's own status note). Step 1 of this job ("read active-tests.md") and step 3 (group ad-sets by `AB-<slug>` pair) have nothing to key off.
2. **`second-brain/ads/README.md` (winner-criteria doc) still does not exist.** Winner-criteria logic, reproduced again from the routine's own instructions so it stays on record:
   - CPR wins if >20% cheaper **and** ≥100 results per variant.
   - Else: CTR wins.
   - Else: engagement rate wins.
   - If neither variant has enough data: verdict = "insufficient — extend test".
3. **Metricool still returns no Meta Ads data** for the connected ad account (`act_988823774641830`, confirmed connected via `getBrandSettings`). Checked both the last-14-days window (2026-12-03 → 2026-12-17) and the available `metaAds` evolution metrics (impressions, reach, spend, clicks) — every day in range returned `0.0` on every metric. There is also no ad-set-level connector exposed for `metaAds` in this account's `getAnalyticsAvailableMetrics` response (only `evolution`, which is account-level, not ad-set-level) — so even with `active-tests.md` in place, Metricool currently has no way to report per-ad-set spend/results needed to resolve a winner. This matches the routine's own fallback: *"Metricool ads coverage limited — Ben must pull manually from Meta Ads Manager."*

## This is the third time this exact gap has been logged

- 2026-09-18: a prior automated run flagged a missing ops vault (no `weekly-review-template.md` etc.).
- 2026-12-03 (`status-2026-W49.md`): this same routine flagged the missing `active-tests.md`/`README.md` and zero Metricool ads data.
- 2026-12-17 (this note): identical gap, still open, two-plus weeks later.

## What Ben should do

- Confirm whether any A/B tests are actually running in Meta Ads Manager right now. If yes: create `second-brain/ads/active-tests.md` (one line per test, `AB-<slug>-vA` / `AB-<slug>-vB` ad-set names) and `second-brain/ads/README.md` (winner-criteria doc, text above), or tell this routine where that list already lives.
- Separately from the ads gap: the Metricool Meta Ads connector for `act_988823774641830` has returned zero rows for at least two weeks running. Worth checking directly in Meta Ads Manager / Metricool's dashboard whether the connector itself has silently broken, versus there simply being no active campaigns — those are different problems with different fixes.
- No ad data, so there is nothing to flag as a winner/loser this week. This is **not** a "no tests are running" conclusion — it's "the routine still has no way to see any tests that might be running." Treat as unknown, not as zero.
