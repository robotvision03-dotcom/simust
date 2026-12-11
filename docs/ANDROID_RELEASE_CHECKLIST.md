# Android release checklist — My SIMUST + SIMUST Operator

Use this list **before every release**. Fix and verify the whole list in one pass — do not ship one-by-one bug patches.

Versions (keep in sync):
- **My SIMUST** `android-mysimust/` → `versionName` + `Prefs.APP_VERSION` + URL `?v=` (current **1.3.22**)
- **SIMUST Operator** `android/` → `versionName` + `Prefs.APP_VERSION` + UA `SIMUSTAndroid/<version>` (current **2.30**)
- Live level badge: while a field is playing, blinking level/sublevel shows after Sim A/B (and Field title)
- Level dropdown (Entry/Activated/…): opens inside viewport, scrollable, tappable on phone/Android

---

## A. My SIMUST (`com.simust.mysimust`)

### Shell / display
1. Scroll up/down works on **Register** (full form reachable; keyboard open + closed).
2. Scroll works on Login, Dashboard, Operator (menu), Settings.
3. Screen fit: no horizontal cut-off on phone (~360dp) and tablet (≥600dp).
4. Orientation Auto / Portrait / Landscape all usable; rotate does not blank WebView.
5. Text zoom settings apply after Save (defaults sane for small phones).
6. Keep screen on toggle works.
7. Soft keyboard does not cover focused Register/Login fields (`adjustResize` + decor fits system windows).
8. Safe areas / notches: content not under status bar or nav bar.
9. Back button: WebView history first, then exit.
10. Offline / host unreachable shows error panel + Retry + Settings.

### Portal flows
11. Open Login (`/login?app=android&v=…`).
12. Register new player: all fields, country/phone, under-16 guardian, **profile image file picker**.
13. Register success → can sign in.
14. Dashboard loads after login (cookies persist across reload).
15. Menu → Dashboard / Login / Register / Operator / Reload / Settings.
16. Operator menu opens remote `/operator` for staff roles.
17. Logout / session expiry returns to login cleanly.
18. Bookings / results / language switch (if used) remain usable on phone width.

### Network / cache
19. Default host `https://my.simust.com` (release: no cleartext).
20. Cache bust `?v=<versionName>` after APK install; Reload clears WebView cache.
21. Lab online / connectivity subtitle updates (Wi‑Fi / cellular).

### Store / package
22. `versionCode` +1, `versionName` bumped, `Prefs.APP_VERSION` matches.
23. Debug APK installs and launches.
24. Release AAB builds signed (`bundleRelease`) for Play when publishing.
25. Privacy policy URL reachable: https://my.simust.com/privacy

---

## B. SIMUST Operator (`com.simust.playsmart`)

### Shell / display
1. Scroll / pan on Operator main, Manual, Results, Settings.
2. Screen fit: Field A + Field B usable on phone; no clipped Realtime Play/Stop.
3. Orientation + text zoom + keep-screen-on (same as My SIMUST).
4. Keyboard does not bury password / search fields.
5. Back / Reload / error panel / host subtitle work.

### Operator / remote (must match web)
6. Staff login (simust / coach) works remotely.
7. After player select, **Realtime Play is active** (not grey).
8. After Play, **Stop is active immediately** (queued remote start must not grey Stop).
9. Pause / Resume when playing.
10. Independent Field A / Field B join while sibling live.
11. Stop one field leaves the other playing.
12. Elite / World Class combined session Stop stays pushable.
13. System power off → on: screensaver stays off (lab/VPS side; verify from app).
14. Lab online banner honest (`/lab-link`), not false offline from expired token.
15. Modes: Operator / Player menu switch loads correct URL.

### Network / cache
16. Public host HTTPS; Lab host configurable for LAN mode.
17. Cache bust `?v=<versionName>`; clearCache on load.
18. UA includes `SIMUSTAndroid/<versionName>`.

### Package
19. `versionCode` +1, `versionName` bumped, Prefs `?v=` + UA match.
20. Debug APK ready for sideload (primary Operator distribution).

---

## C. Shared release gate (both apps)

1. Deploy matching portal HTML to VPS (`update-vps.sh main`) **before** asking testers to open apps.
2. Install fresh APK (uninstall old if cache stuck).
3. Cold start + warm resume both OK.
4. No crash on rotate, background, or deep Register form.
5. Detection / camera / pose paths untouched (Operator shell only loads UI).
6. Smoke on: small phone, large phone, tablet (or emulator equivalents).

---

## D. Build commands

```powershell
# My SIMUST debug + Play bundle
cd android-mysimust
.\gradlew.bat assembleDebug
.\gradlew.bat bundleRelease

# Operator debug (sideload)
cd ..\android
.\gradlew.bat assembleDebug
```

Outputs:
- `android-mysimust/MySIMUST-<ver>-debug.apk`
- `android-mysimust/MySIMUST-<ver>-release.aab`
- `android/SIMUST-<ver>-debug.apk`
