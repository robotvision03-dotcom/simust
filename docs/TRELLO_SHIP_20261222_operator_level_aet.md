# Trello update — operator level stick + My SIMUST AET (2026-12-22)

Board: https://trello.com/b/DFPaujG8/simust-project-management

**Cards created 22 Dec 2026**
- Done: https://trello.com/c/Jr4whFbT
- Verify on lab (Siamak): https://trello.com/c/oiUFs1Is

**Highlight labels:** `Done` (green) · `Verify` (orange) · `Siamak` (yellow)  
Product owner named on cards: **Siamak**

Period covered: **since last email to Siamak (21 Dec 2026)** → **22 Dec 2026**  
Git tip: `b61341e` on `origin/main`

## Done (merged to `main`)

### Remote operator
1. Blink-only top status; scroll-snap Field A/B; C#.T# labels
2. Instagram Stop while Play pending; clear stale Play locks
3. Running badge = level started at Play (not CURRENT DEVELOPMENT LEVEL)
4. Unlocked sublevel selection sticks — no jump to highest unlocked on Play

### My SIMUST
5. AET save/display fix (`aet` → `avg_finishing_time`; finishing times on Stop/save)
6. Latest training C / W in one cell; register error clarity; local Chart.js
7. Native My SIMUST ⋮ menu removed

### Apps
8. Operator **SIMUST 2.43** (`SIMUST-2.43-debug.apk`)
9. My SIMUST **1.3.28**

## Verify (assign / mention **Siamak**)
1. Pick Elite C1.T3 (or any unlocked sublevel ≠ current). Play → badge and highlight stay on that level
2. New session → My SIMUST AET ring shows seconds when times exist; one C / W cell
3. VPS pull: `sudo bash /opt/simust/deploy/update-vps.sh main`

## Deploy checklist
- [x] Pushed `origin/main` (this ship)
- [x] APK built: `android/SIMUST-2.43-debug.apk`
- [x] Code backup zip in simust folder
- [ ] VPS: `sudo bash /opt/simust/deploy/update-vps.sh main`
- [ ] Install SIMUST 2.43 on phone/tablet
- [ ] **Siamak:** review level stick + AET on lab / my.simust.com

## Product summary
Coaches can run any unlocked sublevel without the UI jumping to current development level, and the live badge matches what the lab is playing. My SIMUST Average Execution Time and C/W layout are honest for new sessions.
