# Email draft — daily activities to Siamak (22 Dec 2026)

**Status:** SENT 22 Dec 2026 — From robotvision03@gmail.com → siamak@voetballab.com (Cc zaghros@gmail.com)  
**From:** robotvision03@gmail.com  
**To:** siamak@voetballab.com  
**Cc:** zaghros@gmail.com  
**Subject:** SIMUST Daily Report — 22 Dec 2026

---

Hi Siamak,

Daily report for SIMUST covering work **since the last email (21 December 2026)** through **22 December 2026**.

## Shipped and merged to main (`9ec72c5` → tip)

**Android / remote operator**
- Top status is blink-only (online / running); mobile-data and Lab text removed.
- Field A/B scroll-snap: a small flick switches fields.
- Level names show as C#.T# (not old S/A labels) on operator, docs, and My SIMUST.
- Instagram Stop works while a Play start is still pending.
- Stale “another app is running” locks clear when the lab is idle.
- Running status badge shows the level you actually started (e.g. Elite C1.T3), not CURRENT DEVELOPMENT LEVEL (e.g. High Performance C2.T2).
- Selecting any unlocked sublevel stays on that level for Play — the menu no longer jumps to the highest unlocked set.

**My SIMUST**
- Average Execution Time is saved and shown correctly (lab `aet` → `avg_finishing_time`; finishing times kept on Stop/save).
- Latest training: Correct and Wrong combined in one **C / W** cell.
- Native Android ⋮ account menu removed; clearer coach register errors (e.g. username taken).
- Performance trend chart uses local Chart.js so it loads without CDN.

**Apps**
- Operator APK: **SIMUST 2.43** (`android/SIMUST-2.43-debug.apk`)
- My SIMUST APK: **1.3.28** (`android-mysimust`)

## Ready for your review
1. Install SIMUST 2.43. Pick Elite Players C1.T3 (or any unlocked sublevel below/above current). Press Play — the menu and “▶ … is running” badge must stay on that level, not jump to High Performance C2.T2.
2. Open My SIMUST for a player with a new session after this deploy — Average Execution Time ring should show seconds when Correct times exist; C / W in one cell.
3. VPS: `sudo bash /opt/simust/deploy/update-vps.sh main` (SSH from this PC still needs the Hetzner key).

## Trello
Board: https://trello.com/b/DFPaujG8/simust-project-management  
Done: https://trello.com/c/Jr4whFbT  
Verify: https://trello.com/c/oiUFs1Is  
Ship notes: `docs/TRELLO_SHIP_20261222_operator_level_aet.md`

## Git / apps
- Branch: `main` @ `b61341e`
- Operator APK: `android/SIMUST-2.43-debug.apk`
- Code backup: `simust_code_backup_20261222.zip`

Best regards,  
Omid Moradtala  
AI Software Developer
