/**
 * SIMUST Coach Guide — operator Docs tab.
 * Plain React.createElement (no JSX). Exposes window.CoachGuidePanel.
 */
(function (global) {
  "use strict";

  var h = React.createElement;
  var useState = React.useState;
  var useEffect = React.useEffect;
  var useRef = React.useRef;

  function ms(sec) {
    return String(sec);
  }

  function assetUrl(src) {
    var path = String(src || "");
    if (!path) return path;
    if (/^https?:\/\//i.test(path)) return path;
    var origin = "";
    try {
      origin = String(window.SIMUST_ASSET_BASE || location.origin || "").replace(/\/$/, "");
    } catch (e0) {}
    if (path.charAt(0) === "/" && origin && /^https?:\/\//i.test(origin)) {
      return origin + path;
    }
    return path;
  }

  function img(src, alt) {
    return { src: assetUrl(src), alt: alt || "" };
  }

  var ENTRY_TIMING = [
    { set: "T1", on: "3.000 s", clock10: "30.00 s" },
    { set: "T2", on: "2.700 s", clock10: "27.00 s" },
    { set: "T3", on: "2.433 s", clock10: "24.33 s" },
    { set: "T4", on: "2.200 s", clock10: "22.00 s" },
    { set: "T5", on: "1.967 s", clock10: "19.67 s" },
  ];

  var ELITE_TIMING = [
    { set: "T1", on: "4.500 s", clock12: "54.000 s", clock15: "67.500 s" },
    { set: "T2", on: "4.067 s", clock12: "48.804 s", clock15: "61.005 s" },
    { set: "T3", on: "3.633 s", clock12: "43.596 s", clock15: "54.495 s" },
    { set: "T4", on: "3.267 s", clock12: "39.204 s", clock15: "49.005 s" },
    { set: "T5", on: "2.967 s", clock12: "35.604 s", clock15: "44.505 s" },
  ];

  var ELITE_P2_TIMING = [
    { set: "T1", on: "3.000 s", clock: "30.00 s" },
    { set: "T2", on: "2.867 s", clock: "28.67 s" },
    { set: "T3", on: "2.700 s", clock: "27.00 s" },
    { set: "T4", on: "2.567 s", clock: "25.67 s" },
    { set: "T5", on: "2.433 s", clock: "24.33 s" },
  ];

  /** Full ladder: each playable set holds 5 tests. Actions are counted once per test. */
  var SOFTWARE_LEVELS = [
    { level: "Foundation", components: "4 playlists", sets: 4, testsEach: 5, actionsEach: "10", tests: 20, actions: 200 },
    { level: "Entry", components: "2", sets: 10, testsEach: 5, actionsEach: "10", tests: 50, actions: 500 },
    { level: "Activated", components: "3", sets: 15, testsEach: 5, actionsEach: "10", tests: 75, actions: 750 },
    { level: "High Performance", components: "4", sets: 20, testsEach: 5, actionsEach: "10", tests: 100, actions: 1000 },
    { level: "Elite", components: "5", sets: 25, testsEach: 5, actionsEach: "10 or 12", tests: 125, actions: 1400 },
    { level: "World Class", components: "5", sets: 25, testsEach: 5, actionsEach: "15", tests: 125, actions: 1875 },
  ];

  function formatCount(n) {
    return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  function softwareTotals() {
    var sets = 0;
    var tests = 0;
    var actions = 0;
    SOFTWARE_LEVELS.forEach(function (row) {
      sets += row.sets;
      tests += row.tests;
      actions += row.actions;
    });
    return {
      levels: SOFTWARE_LEVELS.length,
      sets: sets,
      tests: tests,
      actions: actions,
    };
  }

  var NAV = [
    { group: "Start here" },
    { id: "welcome", label: "Welcome" },
    { id: "basics", label: "How a session works" },
    { id: "field-goals", label: "Fields, goals & HIP" },
    { id: "level-map", label: "Level map" },
    { group: "Bands" },
    { id: "foundation", label: "Foundation" },
    { id: "entry", label: "Entry" },
    { id: "activated", label: "Activated" },
    { id: "hp", label: "High Performance" },
    { id: "elite", label: "Elite" },
    { id: "world", label: "World Class" },
    { group: "Players scenarios" },
    { id: "players-formations", label: "All Players formations" },
    { group: "Coach tools" },
    { id: "unlock", label: "Unlock & level-up" },
    { id: "results", label: "Computing results" },
    { id: "timing", label: "Timing tables" },
    { id: "actions-times", label: "Actions and test times" },
    { id: "ap-fac", label: "Action Preference & First Action Preference (Players)" },
    { id: "manual", label: "Manual Coach" },
    { id: "tips", label: "Quick tips" },
  ];

  /** Live formation grids (images/videos) from docs/players_scenarios.html. */
  function playersFormationsEmbed(anchor, title) {
    var hash = anchor ? "#" + String(anchor).replace(/^#/, "") : "";
    return [
      {
        type: "h2",
        text: title || "Seat formations (live doc)",
      },
      {
        type: "p",
        text:
          "Every action shows Field A and Field B with the exact still or video on each screen. Amber outline = goal seat (including L/R mouths). Open full-screen if you need to zoom clips.",
      },
      {
        type: "iframe",
        src: assetUrl("/docs/players-scenarios" + hash),
        title: title || "Players formations",
        height: "78vh",
        referrerPolicy: "no-referrer-when-downgrade",
      },
      {
        type: "callout",
        kind: "tip",
        html:
          '<strong>Full page.</strong> <a href="/docs/players-scenarios' +
          hash +
          '" target="_blank" rel="noopener">Open Players scenarios documentation</a> in a new tab. ' +
          "If images are blank on the phone, the lab/VPS is missing <code>/static/Players-Images</code> — deploy that folder.",
      },
    ];
  }

  /** Shared Action Preference / First Action Preference coach copy. */
  function playersApFacBlocks(opts) {
    opts = opts || {};
    var blocks = [
      {
        type: "h3",
        text: "Action Preference & First Action Preference (preference rings)",
      },
      {
        type: "p",
        text:
          "On Players C1, some actions light two legal pass goals at once — one on the Left half (screens 1–3) and one on the Right half (screens 4–6). Play may light any of the six screens (including 3 and 4). After the test, screen 3 shows Action Preference and screen 4 shows First Action Preference.",
      },
      {
        type: "p",
        text:
          "Action Preference counts which side the athlete finishes first on those dual-goal actions only (Correct). First Action Preference is the side of the first Correct dual-goal action in each test. Screen 3 shows Action Preference as R% / L%; screen 4 shows First Action Preference as Left or Right.",
      },
      {
        type: "table",
        headers: ["Set", "Dual-goal Action Preference share", "Action Preference seating", "Other actions"],
        rows: [
          [
            "C1.T1–T2",
            "30% of actions (3 of 10)",
            "Action Preference actions first, in order",
            "Normal single-pass actions",
          ],
          [
            "C1.T3–T5",
            "50% of actions (5 of 10)",
            "AP seats shuffled randomly",
            "Normal single-pass actions",
          ],
        ],
      },
      {
        type: "callout",
        kind: "tip",
        html:
          "<strong>Coach cue.</strong> On a dual-goal action, tell the athlete either legal pass is Correct — we are measuring which side they choose first, not forcing Left or Right.",
      },
    ];
    if (opts.hpOffside) {
      blocks.push({
        type: "callout",
        kind: "",
        html:
          "<strong>Offside traps.</strong> An action is never both an offside trap and a dual-goal Action Preference. Traps still place posts on screens 3 and 4; other HP actions fill all six screens.",
      });
    }
    return blocks;
  }

  function pageWelcome() {
    return {
      kicker: "Coach handbook",
      title: "Welcome to SIMUST",
      lead:
        "This guide explains every training band in plain language — what the athlete sees, what they must do, how long each cue stays on, and how they unlock the next set.",
      blocks: [
        {
          type: "callout",
          kind: "tip",
          html:
            "<strong>Who this is for.</strong> Coaches and operators who run Field A / Field B sessions. You do not need to know the software internals — only the game rules and timings.",
        },
        {
          type: "h2",
          text: "What SIMUST is",
        },
        {
          type: "p",
          text:
            "SIMUST is a dual-field cognitive football trainer. Players watch screens around the pitch, decide the correct target, and kick a real ball into a goal mouth. The system scores Correct, Wrong, Late, or Miss, then shows short processing and results rings.",
        },
        {
          type: "h2",
          text: "The six bands (easy → hard)",
        },
        {
          type: "map",
          items: [
            { em: "L00", text: "Foundation" },
            { em: "L01", text: "Entry" },
            { em: "L02", text: "Activated" },
            { em: "L03", text: "High Performance" },
            { em: "L04", text: "Elite" },
            { em: "L05", text: "World Class" },
          ],
        },
        {
          type: "p",
          text:
            "Inside most bands you will see Components such as Players, Numbers, Divergent, and Sum. The wall label looks like C1.T3 — Component 1, Test set 3.",
        },
        {
          type: "h2",
          text: "Software statistics",
        },
        {
          type: "p",
          text:
            "These counts are the live training ladder. A level is one band. A set is one playable T-set, such as Entry Players C1.T1. Every set holds 5 tests. Actions are the finishes inside those tests, counted once even when Field A and Field B play together.",
        },
        {
          type: "table",
          headers: ["Item", "Count"],
          rows: (function () {
            var tot = softwareTotals();
            return [
              ["Levels (bands)", String(tot.levels)],
              ["Playable sets", String(tot.sets)],
              ["Tests in each set", "5"],
              ["Tests on the full ladder", formatCount(tot.tests)],
              ["Actions across all tests", formatCount(tot.actions)],
              ["Screens", "12 (Field A 6 + Field B 6)"],
              ["Goal mouths", "12 (A1–A6 and B1–B6)"],
              ["Session length", "30 minutes"],
              ["Foundation unlock", "AE ≥ 65%"],
              ["Later level unlock", "AE ≥ 70%"],
            ];
          })(),
        },
        {
          type: "h3",
          text: "Levels, sets, tests, and actions",
        },
        {
          type: "table",
          headers: [
            "Level",
            "Components",
            "Sets",
            "Tests / set",
            "Actions / test",
            "Tests",
            "Actions",
          ],
          rows: SOFTWARE_LEVELS.map(function (row) {
            return [
              row.level,
              row.components,
              String(row.sets),
              String(row.testsEach),
              row.actionsEach,
              formatCount(row.tests),
              formatCount(row.actions),
            ];
          }).concat([
            (function () {
              var tot = softwareTotals();
              return [
                "All levels",
                "23",
                String(tot.sets),
                "5",
                "10–15",
                formatCount(tot.tests),
                formatCount(tot.actions),
              ];
            })(),
          ]),
        },
        {
          type: "p",
          text:
            "Elite uses 10 actions on Players 1 and Players 2, and 12 actions on Numbers, Divergent, and Sum. World Class uses 15 actions on every test. Foundation is 4 playlists, and each playlist is one set of 5 tests.",
        },
        {
          type: "grid",
          cards: [
            {
              title: "Pass image",
              text: "Kick toward this teammate / pass still.",
              image: img("/static/players/Entry/pass.png", "Entry pass"),
            },
            {
              title: "Opponent still",
              text: "Distractor — do not kick here.",
              image: img(
                "/static/players/Entry/Opponent-PL-01-B.png",
                "Opponent"
              ),
            },
            {
              title: "Elite pass1",
              text: "Elite Players goal image.",
              image: img("/static/players/Elite/pass1.png", "Elite pass1"),
            },
          ],
        },
      ],
    };
  }

  function pageBasics() {
    return {
      kicker: "Session flow",
      title: "How a session works",
      lead:
        "Every set follows the same rhythm. Once you know this loop, every band is easier to coach.",
      blocks: [
        {
          type: "steps",
          items: [
            "Select player(s), band, and Component (for example Entry → Players C1.T1).",
            "Start the smart player. An opening card shows the band name and Component.",
            "A cue appears on the wall screens (player image, number, letter, or sum).",
            "Athlete decides and kicks. The ball must enter the painted Goal Area and hold in the HIP zone.",
            "System shows Correct / Wrong / Late / Miss, then a short processing animation (~4 s) and results rings (~4 s).",
            "When Realtime Play starts, the content appears and that screen's goal area is ready. A correct finish switches immediately to the next action. The test continues until every action is finished or the test clock ends.",
          ],
        },
        {
          type: "h2",
          text: "Words you will hear",
        },
        {
          type: "table",
          headers: ["Term", "Meaning"],
          rows: [
            ["Test clock", "Shared time for all actions in one test. Content stays up until a correct finish or the clock ends."],
            ["Test / set", "A block of actions (5 tests; 10 actions from Entry through High Performance, 10–15 on Elite, at least 15 on World Class)."],
            ["Component (C#)", "Content family: Players, Numbers, Divergent, Sum."],
            ["finish_balls", "Live mode — wait for a real ball goal, not a timer alone."],
            ["Field A / B", "Left and right halves. Elite/World Class often use both as one 12-screen field."],
          ],
        },
        {
          type: "callout",
          kind: "",
          html:
            "<strong>Scoring tip.</strong> Each test has its own board. The final board is the average of those test boards. Open Computing results for ACC, used time, AE, and movement.",
        },
      ],
    };
  }

  function pageFieldGoals() {
    return {
      kicker: "Hardware rules",
      title: "Fields, Goal Area & HIP",
      lead:
        "A Correct pass is not “near the goal”. The ball must enter the Goal Area mesh and change direction there (screen bounce / return) — same rule on Entry through Elite. The red HIP zone is not used for Correct.",
      blocks: [
        {
          type: "h2",
          text: "Screens",
        },
        {
          type: "p",
          text:
            "Each field has mouths A1–A6 (or B1–B6). Foundation and Entry often use one field at a time. Elite Players and Elite/World Class number games treat A+B as twelve screens together.",
        },
        {
          type: "h2",
          text: "Goal Area finish (live pass)",
        },
        {
          type: "steps",
          items: [
            "Green Goal Area lights on the target mouth when the cue is live.",
            "Ball must travel into that painted Goal Area (not only cross a line).",
            "While inside the Goal Area, heading must change more than 15° (hit screen and return).",
            "If the ball leaves the Goal Area without that turn → Wrong / try again on the same screen.",
            "If the turn is good → Correct and the next cue can advance immediately.",
          ],
        },
        {
          type: "callout",
          kind: "warn",
          html:
            "<strong>Coach note.</strong> If Correct feels “late” or never comes, check Goal Area Calibration in Settings (staff). Do not tell the athlete to kick softer until the mesh is verified.",
        },
        {
          type: "h2",
          text: "Independent vs combined",
        },
        {
          type: "table",
          headers: ["Mode", "What coaches see"],
          rows: [
            ["Independent A/B", "Each half can run its own band (dual booking). Stop one field without stopping the other."],
            ["Combined (Elite/WC)", "One decision across 12 screens. Both walls light as one puzzle."],
          ],
        },
      ],
    };
  }

  function pageLevelMap() {
    return {
      kicker: "Overview",
      title: "Level map",
      lead:
        "Use this page as a menu of everything athletes can unlock. Contents are labeled C1, C2, and so on. The wall shows the same C label, for example C1.T1.",
      blocks: [
        {
          type: "table",
          headers: ["Band", "Contents", "Fields"],
          rows: [
            ["Foundation", "SF-30N → SF-180N", "Usually one field"],
            ["Entry", "Players C1 · Numbers C2", "A and/or B"],
            ["Activated", "Players C1 · Numbers C2 · Divergent C3", "A and/or B"],
            ["High Performance", "Players C1 · Numbers C2 · Divergent C3 · Sum C4", "A and/or B"],
            ["Elite", "Players 1 C1 · Numbers C2 · Divergent C3 · Sum C4 · Players 2 C5", "Combined 12 screens"],
            [
              "World Class",
              "Players 2 C1 · Players C2 · Numbers C3 · Divergent C4 · Sum C5",
              "Combined 12 screens",
            ],
          ],
        },
        {
          type: "callout",
          kind: "tip",
          html:
            "<strong>Label rule.</strong> Contents are C1, C2, C3, and later numbers. A wall label such as <em>C1.T1</em> is Content 1, test set 1.",
        },
        {
          type: "h2",
          text: "Typical sizes",
        },
        {
          type: "table",
          headers: ["Family", "Tests", "Actions / test", "Cue style"],
          rows: [
            ["Entry / Activated / HP Players", "5", "10", "Player stills"],
            ["Elite Players 1", "5", "10", "Dual-field stills + AP / side passes"],
            ["Elite Players 2", "5", "10", "Scripted seats (stills)"],
            ["World Class Players 2 / Players", "5", "15", "Scripted video seats"],
            ["Entry / Activated / HP Numbers", "5", "10", "Digits, lowest first"],
            ["Entry / Activated / HP Divergent", "5", "10", "Odd-one-out"],
            ["Elite Numbers & Divergent", "5", "12", "Digits / odd-one-out"],
            ["World Class Numbers & Divergent", "5", "15", "Digits / odd-one-out"],
            ["Sum (HP / Elite / WC)", "5", "10 / 12 / 15", "Encode reference, then pair that sums"],
          ],
        },
      ].concat(
        playersFormationsEmbed("", "All Players formations (Entry → World Class)")
      ),
    };
  }

  function pageFoundation() {
    return {
      kicker: "L00",
      title: "Foundation",
      lead:
        "Foundation builds basic pass timing, screen awareness, and simple decisions before Entry Players.",
      blocks: [
        {
          type: "h2",
          text: "SF scripts (degree spacing)",
        },
        {
          type: "p",
          text:
            "SF-30N, SF-60N, SF-110N, SF-180N place pass cues with increasing spacing difficulty. The test clock is 30.00 s for 10 actions. Athletes pass to the lit screen, and the next action starts as soon as that finish is correct.",
        },
        {
          type: "table",
          headers: ["Playlist", "Idea for coaches"],
          rows: [
            ["SF-30N", "Closest / easiest spacing — first unlock chain."],
            ["SF-60N", "Wider jumps between screens."],
            ["SF-110N", "Harder travel patterns."],
            ["SF-180N", "Largest spacing before Entry."],
          ],
        },
        {
          type: "callout",
          kind: "",
          html:
            "<strong>Unlock.</strong> Foundation uses AE ≥ <strong>65%</strong> to open the next SF / playlist. Passing the last Foundation set opens Entry Players C1.T1.",
        },
      ],
    };
  }

  function pageEntry() {
    return {
      kicker: "L01 · Entry",
      title: "Entry band",
      lead:
        "Entry teaches “find the pass among stills” and then “always clear the lowest number”. Timing starts gentle and gets 10% faster each Component set.",
      blocks: [
        {
          type: "h2",
          text: "Players — C1",
        },
        {
          type: "p",
          text:
            "5 tests × 10 actions. Always 4 lit screens per field. On most actions, kick only the single pass image — opponents / teammates are distractors. On a share of actions, two pass goals light at once (pass + pass-copy on opposite halves) so we can measure Left vs Right preference (Action Preference / First Action Preference).",
        },
        {
          type: "table",
          headers: ["Set", "Layout", "Dual-goal AP"],
          rows: [
            [
              "C1.T1–T2",
              "4 lit screens; Action Preference actions first in order",
              "30% of actions — pass + pass-copy",
            ],
            [
              "C1.T3–T5",
              "4 lit screens; AP seats shuffled",
              "50% of actions — same dual-goal rule",
            ],
          ],
        },
      ]
        .concat(playersApFacBlocks())
        .concat(playersFormationsEmbed("entry", "Entry Players — all formations"))
        .concat([
        {
          type: "grid",
          cards: [
            {
              title: "Pass",
              text: "Correct target",
              image: img("/static/players/Entry/pass.png", "pass"),
            },
            {
              title: "Pass-copy",
              text: "Second AP goal",
              image: img("/static/players/Entry/pass-copy.png", "pass-copy"),
            },
            {
              title: "Teammate",
              text: "Friendly distractor",
              image: img(
                "/static/players/Entry/Teammate-PL-01-B.png",
                "teammate"
              ),
            },
            {
              title: "Opponent",
              text: "Do not pass here",
              image: img(
                "/static/players/Entry/Opponent-PL-02-B.png",
                "opponent"
              ),
            },
          ],
        },
        {
          type: "h2",
          text: "Numbers — C2",
        },
        {
          type: "p",
          text:
            "5 tests × 10 actions. Six numbers appear. Always pass the lowest remaining number; that screen clears. After the six screens clear, the same layout refills and the lowest-number pass continues until the test has 10 actions. Field B can mirror the same puzzle.",
        },
        {
          type: "table",
          headers: ["Test", "Number layout idea"],
          rows: [
            ["T1", "Digit N on screen N (1→6)."],
            ["T2", "Reversed: digit N on screen 7−N."],
            ["T3–T5", "Digits 1–6 shuffled onto the six screens."],
          ],
        },
        {
          type: "h2",
          text: "Entry timing (Players & Numbers)",
        },
        {
          type: "table",
          headers: ["Set", "Actions", "On", "Test time"],
          rows: ENTRY_TIMING.map(function (r) {
            return [r.set, "10", r.on, r.clock10];
          }),
        },
        {
          type: "callout",
          kind: "tip",
          html:
            "<strong>Floor.</strong> On time never goes below ~1.8 s. The next action starts as soon as the finish is correct.",
        },
      ]),
    };
  }

  function pageActivated() {
    return {
      kicker: "L02 · Activated",
      title: "Activated band",
      lead:
        "Activated adds dual-goal Action Preference / First Action Preference work and odd-one-out thinking while keeping Entry-style timing. Pass-left / pass-right side goals stay on Elite only.",
      blocks: [
        {
          type: "h2",
          text: "Players — C1",
        },
        {
          type: "p",
          text:
            "5 × 10 actions on 5 lit screens. Pass among teammate + opponents using center passes only (pass / pass3 / pass-copy). A share of actions are dual-goal AP (pass + pass-copy on opposite halves). No pass-left / pass-right here.",
        },
        {
          type: "table",
          headers: ["Set", "Scenario"],
          rows: [
            [
              "C1.T1–T2",
              "5 lit screens; center pass + distractors; 30% dual-goal AP in order.",
            ],
            [
              "C1.T3–T5",
              "5 lit screens; 50% dual-goal AP shuffled; remaining center single-pass.",
            ],
          ],
        },
      ]
        .concat(playersApFacBlocks())
        .concat(playersFormationsEmbed("activated", "Activated Players — all formations"))
        .concat([
        {
          type: "grid",
          cards: [
            {
              title: "Pass",
              text: "Center target",
              image: img("/static/players/Activated/pass.png", "pass"),
            },
            {
              title: "Pass-copy",
              text: "Second AP goal",
              image: img("/static/players/Activated/pass-copy.png", "pass-copy"),
            },
            {
              title: "Opponent",
              text: "Distractor",
              image: img(
                "/static/players/Activated/Opponent-PL-04-B.png",
                "opponent"
              ),
            },
          ],
        },
        {
          type: "h2",
          text: "Numbers — C2",
        },
        {
          type: "p",
          text:
            "Same “lowest number first” game as Entry, but with Activated number sheets (for example T1: 10, 30, 50, 60, 40, 20). Timing matches Entry decay.",
        },
        {
          type: "h2",
          text: "Divergent — C3",
        },
        {
          type: "p",
          text:
            "5 tests × 10 actions. Odd-one-out on each field: five screens match, one is different. Kick the different screen. Early tests use 1-digit numbers; later tests use 2–3 digits or similar letter triples (LOL vs TOL).",
        },
        {
          type: "callout",
          kind: "",
          html:
            "<strong>Timing.</strong> Same table as Entry (3.0 s → ~2.0 s). Completing Divergent C3.T5 opens High Performance Players C1.T1.",
        },
      ]),
    };
  }

  function pageHp() {
    return {
      kicker: "L03 · High Performance",
      title: "High Performance band",
      lead:
        "HP raises clutter, mixes dual-goal Action Preference / First Action Preference with offside-trap pictures, and introduces Sum — encode a red reference, then find two numbers that add to it. No pass-left / pass-right on HP.",
      blocks: [
        {
          type: "h2",
          text: "Players — C1",
        },
        {
          type: "p",
          text:
            "Pass among HP stills on all 6 screens. Each test mixes three kinds of action: normal single-pass, dual-goal AP (pass + pass-copy), and offside-trap crosses. Offside traps put posts on screens 3 and 4; dual-goal AP never shares an action with a trap.",
        },
        {
          type: "table",
          headers: ["Set", "AP", "Offside traps", "Normal passes"],
          rows: [
            [
              "C1.T1–T2",
              "30% (3 of 10) first, in order",
              "Up to 4 trap patterns on the remaining seats",
              "Fill the rest",
            ],
            [
              "C1.T3–T5",
              "50% (5 of 10) shuffled",
              "Traps on the seats left after AP (never overlapping)",
              "Fill any leftover",
            ],
          ],
        },
      ]
        .concat(playersApFacBlocks({ hpOffside: true }))
        .concat(playersFormationsEmbed("hp", "High Performance Players — all formations"))
        .concat([
        {
          type: "grid",
          cards: [
            {
              title: "Pass",
              text: "Legal target",
              image: img(
                "/static/players/high_performance/pass.png",
                "HP pass"
              ),
            },
            {
              title: "Pass-copy",
              text: "Second AP goal",
              image: img(
                "/static/players/high_performance/pass-copy.png",
                "HP pass-copy"
              ),
            },
            {
              title: "Offside trap",
              text: "Cross trap still",
              image: img(
                "/static/players/high_performance/Cross-OffSide-Trap-01-B.png",
                "trap"
              ),
            },
            {
              title: "Left post",
              text: "Post marker (traps)",
              image: img(
                "/static/players/high_performance/left_post.jpeg",
                "left post"
              ),
            },
            {
              title: "Defending",
              text: "Pressure still",
              image: img(
                "/static/players/high_performance/SIMUST-Defending-08-01-B.png",
                "defend"
              ),
            },
          ],
        },
        {
          type: "h2",
          text: "Numbers — C2",
        },
        {
          type: "p",
          text:
            "Six numbers from 1–100. Clear lowest → next lowest. Each test uses one solid background colour shared by all screens.",
        },
        {
          type: "h2",
          text: "Divergent — C3",
        },
        {
          type: "p",
          text:
            "Odd-one-out with HP styling. Middle letter / symbol emphasis on some sets. Kick the screen that does not belong.",
        },
        {
          type: "h2",
          text: "Sum — C4",
        },
        {
          type: "steps",
          items: [
            "Encode phase: a red reference number appears on all screens (T1–T2: ~4 s, T3–T5: ~3 s).",
            "Answer phase: screens show numbers. Find a pair that sums to the reference.",
            "Budget 100 s per test for answers (10 actions × 10 s).",
            "Kick one of the correct pair mouths using Goal Area + HIP.",
          ],
        },
      ]),
    };
  }

  function pageApFac() {
    return {
      kicker: "Players metrics",
      title: "Action Preference & First Action Preference",
      lead:
        "Action Preference and First Action Preference measure Left vs Right finishing choice on dual-goal Players actions (Entry, Activated, High Performance, and Elite C1).",
      blocks: [
        {
          type: "h2",
          text: "What the athlete sees",
        },
        {
          type: "p",
          text:
            "On a dual-goal Action Preference action, two legal pass pictures light at once — one on the Left half (arena screens 1–3) and one on the Right half (4–6). Any of the six screens may light during play. Either goal is Correct; we record which side they finish first.",
        },
        {
          type: "h2",
          text: "How much Action Preference per test",
        },
        {
          type: "table",
          headers: ["Players set", "Dual-goal Action Preference", "Seating", "Lit screens"],
          rows: [
            ["C1.T1–T2", "30% (3 of 10)", "Action Preference first, in order", "Entry 4 · Activated 5 · HP 6"],
            ["C1.T3–T5", "50% (5 of 10)", "Action Preference shuffled", "Entry 4 · Activated 5 · HP 6"],
          ],
        },
        {
          type: "h2",
          text: "Results rings",
        },
        {
          type: "table",
          headers: ["Screen", "Metric", "Meaning"],
          rows: [
            [
              "3",
              "Action Preference",
              "Among Correct dual-goal finishes: share that went Right vs Left — shown as R% / L%",
            ],
            [
              "4",
              "First Action Preference",
              "Per test, the side of the first dual-goal action that was Correct — Left or Right",
            ],
          ],
        },
        {
          type: "callout",
          kind: "tip",
          html:
            "<strong>Bands.</strong> Same Action Preference / First Action Preference rules on Entry, Activated, High Performance, and Elite Players. Pass-left / pass-right side goals are Elite-only (not Activated or HP). On HP, offside-trap actions never run at the same time as dual-goal Action Preference. On Elite, Action Preference seats advance on the first finish (normal multi-goal seats still require every mouth).",
        },
        {
          type: "p",
          text:
            "Simple single-pass actions still matter for Accuracy and Efficiency — they just do not move the Action Preference or First Action Preference rings.",
        },
      ],
    };
  }

  function pageElite() {
    return {
      kicker: "L04 · Elite",
      title: "Elite band",
      lead:
        "Elite merges Field A and Field B into one 12-screen puzzle. Players C1 uses dual-goal Action Preference / First Action Preference seats and is the only Players band that mixes pass-left / pass-right side goals; later Components use 12 actions per test.",
      blocks: [
        {
          type: "h2",
          text: "Players — C1 (dual field)",
        },
        {
          type: "p",
          text:
            "Both fields light together. Pass among Elite PNGs. Normal multi-goal actions still require every listed mouth before advance. Dual-goal AP seats light pass1 + pass-copy on opposite halves and advance on the first finish so Left/Right preference is measured. From C1.T3, non-AP seats may use pass-left / pass-right side targets.",
        },
        {
          type: "table",
          headers: ["Set", "Images", "Pass / AP", "Actions"],
          rows: [
            ["C1.T1", "6 images on 12 screens (3 / field)", "pass1 · 30% dual-goal AP in order", "10 / test"],
            ["C1.T2", "8 images on 12 screens", "pass1 · 30% dual-goal AP in order", "10 / test"],
            ["C1.T3", "12 images on 12 screens", "pass1 · 50% AP shuffled · side L/R on some seats", "10 / test"],
            ["C1.T4–T5", "12 images", "pass1/2/3 · 50% AP · side L/R on some seats", "10 / test"],
          ],
        },
      ]
        .concat(playersApFacBlocks())
        .concat(playersFormationsEmbed("elite1", "Elite Players 1 — all formations"))
        .concat(playersFormationsEmbed("elite2", "Elite Players 2 — scripted formations"))
        .concat([
        {
          type: "grid",
          cards: [
            {
              title: "pass1",
              text: "Primary pass",
              image: img("/static/players/Elite/pass1.png", "pass1"),
            },
            {
              title: "pass-copy",
              text: "Second AP goal",
              image: img("/static/players/Elite/pass-copy.png", "pass-copy"),
            },
            {
              title: "pass2",
              text: "T4–T5 target",
              image: img("/static/players/Elite/pass2.png", "pass2"),
            },
            {
              title: "pass3",
              text: "T4–T5 target",
              image: img("/static/players/Elite/pass3.png", "pass3"),
            },
            {
              title: "Pass left",
              text: "Side goal L (T3+)",
              image: img("/static/players/Elite/pass-left.png", "pass left"),
            },
            {
              title: "Pass right",
              text: "Side goal R (T3+)",
              image: img("/static/players/Elite/pass-right.png", "pass right"),
            },
            {
              title: "Opponent",
              text: "Distractor",
              image: img(
                "/static/players/Elite/Opponent-PL-05-B.png",
                "opponent"
              ),
            },
            {
              title: "Defending",
              text: "Pressure still",
              image: img(
                "/static/players/Elite/SIMUST-Defending-08-01-B.png",
                "defend"
              ),
            },
            {
              title: "Teammate",
              text: "Friendly still",
              image: img(
                "/static/players/Elite/Teammate-PL-01-B.png",
                "teammate"
              ),
            },
          ],
        },
        {
          type: "callout",
          kind: "tip",
          html:
            "<strong>Timing on Players C1.</strong> 10 actions. Test time starts at 30.00 s and each later set is 10% shorter. This uses the Entry clock, not the Elite number clock.",
        },
        {
          type: "h2",
          text: "Numbers — C2",
        },
        {
          type: "p",
          text:
            "12 of 22 pool numbers across A+B. Always clear the lowest remaining. Lowest-done screen can turn orange 00. On clock starts at 4.5 s; each later set is 10% faster (floor ~2.5 s). A correct finish switches immediately to the next action.",
        },
        {
          type: "table",
          headers: ["Set", "Actions", "On", "Test time"],
          rows: ELITE_TIMING.map(function (r) {
            return [r.set, "12", r.on, r.clock12];
          }),
        },
        {
          type: "h2",
          text: "Divergent — C3",
        },
        {
          type: "p",
          text:
            "Odd-one-out on the combined field with symbols / shapes on later tests. Same Elite On timing (C3 floor ~2.6 s).",
        },
        {
          type: "h2",
          text: "Sum — C4",
        },
        {
          type: "p",
          text:
            "Encode a red two-digit reference (&lt; 50) for 3 s, then 12 answer actions with a 120 s test budget. Find pair(s) that sum to the reference on the 12-screen field.",
        },
      ]),
    };
  }

  function pageWorld() {
    return {
      kicker: "L05 · World Class",
      title: "World Class band",
      lead:
        "World Class is the top combined-field band. Every test has at least 15 actions. Players 2 C1 comes first, then Players, Numbers, Divergent, and Sum on the 12-screen field.",
      blocks: [
        {
          type: "h2",
          text: "Players 2 — C1 · videos",
        },
        {
          type: "p",
          text:
            "World Class Players 2 uses 5 in-set tests × 15 actions. Media from static/Players-Videos. Center goals use Teammate-AskingForBall (folder 02) — never pass.png or opponents. Cross L/R goals use any Left/Right clip from folder 03 (correct only if the ball enters the goal mouth). Posts stay as stills. No duplicate video inside one action; tests 2–5 reuse the same clips while seats rotate, and offside layouts stay fixed.",
        },
        {
          type: "table",
          headers: ["Action idea", "Goal rule", "Coach cue"],
          rows: [
            ["a1 / a3 / a6 / a7 / a8 center", "Teammate asking video on seat", "Kick the asking teammate (center mouth)."],
            ["a2 / a5 cross", "Cross Left/Right video + L/R mouth", "Ball must enter the side goal — no return needed."],
            ["a7 dual", "A1 + A5 both required", "Clear both mouths (first hit clears that seat only)."],
            ["a8 either", "A1 or B7 (posts on B3/B4)", "B2 = Neutral-Duo; B5 = OffSide-Trap-Right distractor."],
            ["a9 paint", "B7 only", "B1 = Neutral-Duo; B6 = defender-Neutral-06."],
          ],
        },
        {
          type: "table",
          headers: ["Sub-level", "On", "Note"],
          rows: [
            ["C1.T1", "2.00 s", "15 actions, test clock 30.00 s"],
            ["C1.T2", "2.00 s", "Same clock on every set"],
            ["C1.T3", "2.00 s", "Same clock on every set"],
            ["C1.T4", "2.00 s", "Same clock on every set"],
            ["C1.T5", "2.00 s", "Same clock on every set"],
          ],
        },
      ]
        .concat(playersFormationsEmbed("wc", "World Class Players — all formations"))
        .concat([
        {
          type: "h2",
          text: "Numbers — C3",
        },
        {
          type: "p",
          text:
            "Same lowest-number clear as Elite, extended to 15 actions. After the 12 screens clear, the next pool numbers refill the field and the lowest remaining number continues. World Class changes background colour every action and rotates digit colours for readability.",
        },
        {
          type: "h2",
          text: "Divergent — C4",
        },
        {
          type: "p",
          text:
            "Odd-one-out with animated camouflage themes: flowers → fruits → animals → space → orbs across T1–T5. Harder visual search than Elite.",
        },
        {
          type: "h2",
          text: "Sum — C5",
        },
        {
          type: "p",
          text:
            "Encode red reference between 51 and 99 (3 s), then 15 actions / 150 s budget. Pair sum on the combined field — larger numbers than Elite.",
        },
        {
          type: "table",
          headers: ["Component", "Wall label", "Coach one-liner"],
          rows: [
            ["Players 2", "C1.T1–T5", "Scripted video seats; asking / cross / posts / traps."],
            ["Players", "C2.T1–T5", "Second Players video pack."],
            ["Numbers", "C3.T1–T5", "Lowest of 12; colours change every action."],
            ["Divergent", "C4.T1–T5", "Find the odd screen in motion camouflage."],
            ["Sum", "C5.T1–T5", "Remember 51–99 reference; kick a summing pair."],
          ],
        },
        {
          type: "callout",
          kind: "",
          html:
            "<strong>End of path.</strong> World Class Sum C5.T5 is the final unlock in the development ladder.",
        },
      ]),
    };
  }

  function pagePlayersFormations() {
    return {
      kicker: "Players · documentation",
      title: "All Players formations",
      lead:
        "Complete seat-by-seat documentation for Entry, Activated, High Performance, Elite Players 1, Elite Players 2, and World Class — with stills and videos on every screen.",
      blocks: playersFormationsEmbed("", "Full Players scenarios document"),
    };
  }

  function pageResults() {
    return {
      kicker: "Scoring",
      title: "Computing results",
      lead:
        "Every test writes a per-video board. After the last test, the final board averages those boards. Level-up uses the final AE only.",
      blocks: [
        {
          type: "h2",
          text: "Per-video board",
        },
        {
          type: "p",
          text:
            "A video is one test inside a set. The wall shows that test’s rings for about 4 seconds. The same numbers are saved as the per-video board.",
        },
        {
          type: "table",
          headers: ["Screen", "Ring", "What it shows"],
          rows: [
            ["A1 / B1", "Execution time", "Answer time at the last Correct goal / test clock, for example 8.50s / 120.00s"],
            ["A2 / B2", "Accuracy (ACC)", "Correct finishes divided by the actions in the test"],
            ["A3 / B3", "Action Preference", "Right / Left share on dual-goal Players actions. Other Components show the band logo."],
            ["A4 / B4", "First Action Preference", "Side of the first Correct dual-goal finish. Other Components show the band logo."],
            ["A5 / B5", "Action Efficiency (AE)", "Average of the action scores in that test"],
            ["A6 / B6", "Displacement", "Whole metres travelled in that test"],
          ],
        },
        {
          type: "p",
          text:
            "Action Preference and First Action Preference appear on Entry, Activated, High Performance, and Elite Players C1. World Class, Numbers, Divergent, Sum, and Elite Players 2 keep the logo on screens 3 and 4.",
        },
        {
          type: "h2",
          text: "Correct, Wrong, and accuracy",
        },
        {
          type: "p",
          text:
            "A live finish is Correct or Wrong. An action still unfinished when the test clock ends is Wrong. Missing actions are also Wrong, so accuracy always uses the full action count of the test.",
        },
        {
          type: "callout",
          kind: "",
          html:
            "<strong>Accuracy.</strong> ACC = Correct finishes ÷ actions in the test × 100. Ten Correct finishes in a 10-action test is 100%. Nine Correct and one Wrong is 90%.",
        },
        {
          type: "p",
          text:
            "If a test has no Correct finish, every ring on that board is 0: accuracy, AE, displacement, and displayed time.",
        },
        {
          type: "h2",
          text: "Execution time",
        },
        {
          type: "p",
          text:
            "The test clock is the shared budget for every action in that test. If every action is Correct, used time is the clock of the last Correct finish. If any action is Wrong, used time is the full test clock.",
        },
        {
          type: "p",
          text:
            "On Sum tests, the reference number is shown first. That display, and the short blank after it, stay outside the answer clock. The execution clock starts when the answer screens appear and records the clock when the ball reaches the goal. Used time is that goal clock. The reference seconds and the camera delay stay outside it.",
        },
        {
          type: "table",
          headers: ["Sum band", "Reference", "Answer clock"],
          rows: [
            ["High Performance Sum C4, T1–T2", "4 s", "100 s"],
            ["High Performance Sum C4, T3–T5", "3 s", "100 s"],
            ["Elite Sum C4", "3 s", "120 s"],
            ["World Class Sum C5", "3 s", "150 s"],
          ],
        },
        {
          type: "h2",
          text: "Action Efficiency",
        },
        {
          type: "p",
          text:
            "Each action gets a score from 0 to 100. The per-video AE is the average of those action scores. Four parts make the action score:",
        },
        {
          type: "table",
          headers: ["Part", "Weight", "How it is scored"],
          rows: [
            ["Priority", "40%", "Priority ÷ 90 × 100"],
            ["Accuracy of that action", "30%", "Correct = 100. Wrong = 0."],
            ["Time", "20%", "30% of the clock used, or less, scores 100. 100% used scores 0. Linear between."],
            ["Movement", "10%", "Best and worst metre bands below. Linear between."],
          ],
        },
        {
          type: "p",
          text:
            "The time part uses the test’s used-time percentage, so every action in the same test shares the same time score. The movement part also uses the whole test’s metres.",
        },
        {
          type: "h3",
          text: "Priority",
        },
        {
          type: "p",
          text:
            "Priority matters when one test contains at least two action types. A test whose actions are all one type uses priority 10 for every action.",
        },
        {
          type: "table",
          headers: ["Action in a mixed test", "Priority"],
          rows: [
            ["GOAL", "90"],
            ["TARGET on 9L, 6L, 9R, or 6R", "85"],
            ["PASS", "70"],
            ["TARGET on another screen", "50"],
            ["PRESS", "30"],
            ["Every action the same type, for example all PASS or all GOAL", "10"],
          ],
        },
        {
          type: "h3",
          text: "Movement bands",
        },
        {
          type: "table",
          headers: ["Actions in the test", "Score 100 at or below", "Score 0 at or above"],
          rows: [
            ["10", "5.0 m", "20.0 m"],
            ["12", "6.0 m", "24.0 m"],
            ["15", "7.5 m", "30.0 m"],
          ],
        },
        {
          type: "p",
          text:
            "The 10-action band is 5 m for 100 and 20 m for 0. Longer tests scale both ends by action count ÷ 10. Displacement on the ring is the whole-metre value of the metres used in this score.",
        },
        {
          type: "h2",
          text: "Worked per-video example",
        },
        {
          type: "p",
          text:
            "Ten PASS actions, every finish Correct, last finish at 9.00 s of a 30.00 s clock, 8 m travelled. All actions are PASS, so priority is 10.",
        },
        {
          type: "table",
          headers: ["Item", "Value"],
          rows: [
            ["ACC", "10 ÷ 10 × 100 = 100%"],
            ["Used time", "9.00 s / 30.00 s. Time used = 30%, so the time score is 100."],
            ["Priority score", "10 ÷ 90 × 100 = 11.11"],
            ["Movement score", "8 m sits between 5 m and 20 m: (20 − 8) ÷ 15 × 100 = 80"],
            ["Action AE", "0.40×11.11 + 0.30×100 + 0.20×100 + 0.10×80 = 62.44"],
            ["Per-video AE", "Every action uses the same test time and metres, so the board AE is 62%"],
          ],
        },
        {
          type: "p",
          text:
            "If one of those ten finishes is Wrong, used time becomes the full 30.00 s and the time score becomes 0. ACC becomes 90%. The nine Correct actions score 42.44 each and the Wrong action scores 12.44. The per-video AE is then 39%.",
        },
        {
          type: "p",
          text:
            "A mixed test of five GOAL and five PASS, all Correct, 30% time used, and 8 m, keeps GOAL at 90 and PASS at 70. GOAL actions score 98.00 and PASS actions score 89.11. The per-video AE is 94%.",
        },
        {
          type: "h2",
          text: "Elite and World Class on 12 screens",
        },
        {
          type: "p",
          text:
            "Elite and World Class play Field A and Field B as one 12-screen field. The field where the player name was selected is the score field. Results for that player are registered on the score field. The other half still shows its own result lane.",
        },
        {
          type: "p",
          text:
            "Accuracy and used time come from the merged 12-screen finishes. Each half’s AE uses that half’s metres. The final that unlocks the next set uses only the score-field player.",
        },
        {
          type: "table",
          headers: ["Lane", "Per-video screens"],
          rows: [
            ["Field A", "A1 time, A2 accuracy, A3 preference or logo, A4 first preference or logo, A5 AE, A6 displacement"],
            ["Field B", "B1 time, B2 accuracy, B3 preference or logo, B4 first preference or logo, B5 AE, B6 displacement"],
          ],
        },
        {
          type: "h2",
          text: "Final board",
        },
        {
          type: "p",
          text:
            "A set has 5 tests. After test 5, the final board averages the five per-video boards.",
        },
        {
          type: "table",
          headers: ["Final ring", "Computation"],
          rows: [
            ["Accuracy", "Average of the five per-video ACC values"],
            ["AE", "Average of the five per-video AE values"],
            ["Execution time", "Average of the five per-video used times, and average of the five time-ring percentages"],
            ["Displacement", "Average of the five per-video whole-metre boards"],
            ["Action Preference", "Left and Right counts are added across the tests, then shown as Right % / Left %"],
            ["First Action Preference", "Left and Right first-choice counts are added across the tests"],
          ],
        },
        {
          type: "callout",
          kind: "tip",
          html:
            "<strong>Example final.</strong> Per-video AE values 62, 70, 80, 75, and 68 average to 71. Foundation unlocks the next set at final AE 65% or higher. Entry through World Class unlock at final AE 70% or higher. Unlock uses final AE only.",
        },
        {
          type: "h2",
          text: "Level computing scenarios",
        },
        {
          type: "p",
          text:
            "Level-up uses the final AE of the set. These scenarios show how the same rules change the board.",
        },
        {
          type: "table",
          headers: ["Scenario", "What the board uses", "Level result"],
          rows: [
            ["All actions the same type, for example Elite Sum all PASS", "Priority 10. ACC, answer time, and metres still count.", "Measured AE is lower than a mixed test. Unlock still needs final AE 70%, or 65% on Foundation."],
            ["Mixed types, for example GOAL and PASS in one test", "GOAL 90 and PASS 70. Priority changes the AE.", "A strong mixed board can sit above the unlock line."],
            ["Elite Sum answers after a 3 s reference", "Used time is the answer clock at each goal. The 3 s reference is left out.", "A 12-goal test can finish near 8 s of answers on a 120 s clock. Time score stays 100 because less than 30% of the clock was used."],
            ["Any Wrong, or the clock ends with actions left", "Used time becomes the full test clock. Unfinished actions are Wrong.", "ACC falls and the time score becomes 0."],
            ["Simulator Mode 2, all PASS, measured AE about 54%", "The measured board is kept, then AE is raised to 76% on the simulated half.", "76% is above the 70% unlock line, so the set can level up."],
            ["Real play or Mode 1", "Measured AE. Mode 1 only replaces movement with 10–15 m when there is a Correct finish.", "Unlock uses that measured final AE."],
            ["Elite or World Class, player selected on Field A", "The final and the level-up use Field A. Field B still shows its own lane.", "Only the selected player’s score field opens the next set."],
          ],
        },
        {
          type: "callout",
          kind: "",
          html:
            "<strong>Why AE can drop a little.</strong> An all-PASS Mode 2 board used to measure about 81% while PASS priority was 70. With priority 10 the measured AE is about 54%. Mode 2 then shows 76%, which is a small drop from 81% and still above the unlock line.",
        },
        {
          type: "h2",
          text: "Simulator boards",
        },
        {
          type: "table",
          headers: ["Mode", "What the board uses"],
          rows: [
            ["Real play", "Measured Correct / Wrong, measured clock, and measured metres"],
            ["Simulator Mode 1", "Measured accuracy, AE, and time. When at least one finish is Correct, movement is a stable whole metre from 10 to 15."],
            ["Simulator Mode 2", "Measured board, then AE is kept above 75%. A measured AE of 75% or lower is shown as 76%. Mode 2 finals unlock."],
          ],
        },
      ],
    };
  }

  function pageUnlock() {
    return {
      kicker: "Progression",
      title: "Unlock & level-up",
      lead:
        "Athletes move set-by-set. Finals after a set decide whether the next Component / band opens.",
      blocks: [
        {
          type: "h2",
          text: "Unlock thresholds",
        },
        {
          type: "table",
          headers: ["Band", "Gate"],
          rows: [
            ["Foundation", "AE ≥ 65%"],
            ["Entry → World Class", "AE ≥ 70% (ACC does not gate unlock)"],
          ],
        },
        {
          type: "h2",
          text: "Band hand-offs (examples)",
        },
        {
          type: "table",
          headers: ["After you pass…", "Next opens…"],
          rows: [
            ["Last Foundation playlist", "Entry Players C1.T1"],
            ["Entry Numbers last set", "Activated Players C1.T1"],
            ["Activated Divergent last set", "HP Players C1.T1"],
            ["HP Sum last set", "Elite Players C1.T1"],
            ["Elite Sum last set", "World Class Players C1.T1"],
            ["World Class Sum last set", "End of ladder"],
          ],
        },
        {
          type: "p",
          text:
            "Inside a band, T1→T2→…→T5 unlock in order for each Component, then the next Component starts at T1.",
        },
        {
          type: "callout",
          kind: "tip",
          html:
            "<strong>Promotion clips.</strong> When a band opens, a short wall video can play (foundation_to_entry, entry_to_activated, … elite_to_world_class).",
        },
      ],
    };
  }

  function pageActionsTimes() {
    function entryRows(band, content) {
      return ENTRY_TIMING.map(function (r, i) {
        return [band, content, r.set, "10", r.on, r.clock10, i === 0 ? "—" : "10% shorter"];
      });
    }
    function eliteRows(band, content, actions, clockKey) {
      return ELITE_TIMING.map(function (r, i) {
        return [band, content, r.set, String(actions), r.on, r[clockKey], i === 0 ? "—" : "10% shorter"];
      });
    }
    var rows = []
      .concat([["Foundation", "SF-30N", "T1–T5", "10", "3.000 s", "30.00 s", "none"]])
      .concat([["Foundation", "SF-60N", "T1–T5", "10", "3.000 s", "30.00 s", "none"]])
      .concat([["Foundation", "SF-110N", "T1–T5", "10", "3.000 s", "30.00 s", "none"]])
      .concat([["Foundation", "SF-180N", "T1–T5", "10", "3.000 s", "30.00 s", "none"]])
      .concat(entryRows("Entry", "Players C1"))
      .concat(entryRows("Entry", "Numbers C2"))
      .concat(entryRows("Activated", "Players C1"))
      .concat(entryRows("Activated", "Numbers C2"))
      .concat(entryRows("Activated", "Divergent C3"))
      .concat(entryRows("High Performance", "Players C1"))
      .concat(entryRows("High Performance", "Numbers C2"))
      .concat(entryRows("High Performance", "Divergent C3"))
      .concat([["High Performance", "Sum C4", "T1–T2", "10", "10.000 s", "100.00 s", "none"]])
      .concat([["High Performance", "Sum C4", "T3–T5", "10", "10.000 s", "100.00 s", "none"]])
      .concat(entryRows("Elite", "Players 1 C1"))
      .concat(eliteRows("Elite", "Numbers C2", 12, "clock12"))
      .concat(eliteRows("Elite", "Divergent C3", 12, "clock12"))
      .concat([["Elite", "Sum C4", "T1–T5", "12", "10.000 s", "120.00 s", "none"]])
      .concat(ELITE_P2_TIMING.map(function (r, i) {
        return ["Elite", "Players 2 C5", r.set, "10", r.on, r.clock, i === 0 ? "—" : "5% shorter"];
      }))
      .concat([["World Class", "Players 2 C1", "T1–T5", "15", "2.000 s", "30.00 s", "none"]])
      .concat([["World Class", "Players C2", "T1–T5", "15", "2.000 s", "30.00 s", "none"]])
      .concat(eliteRows("World Class", "Numbers C3", 15, "clock15"))
      .concat(eliteRows("World Class", "Divergent C4", 15, "clock15"))
      .concat([["World Class", "Sum C5", "T1–T5", "15", "10.000 s", "150.00 s", "none"]]);
    return {
      kicker: "Reference",
      title: "Actions and test times",
      lead:
        "Each row is one test set. The 5 tests inside a set share the same action count and clock. The clock shortens only when the next set opens after a successful pass.",
      blocks: [
        {
          type: "p",
          text:
            "Actions is the number of finishes in one test. Test time is the shared clock for that test. Finish-balls time is On × actions, except Sum sets, which keep a fixed answer clock. There is no gap between actions: the content and its goal area start together, and a correct finish switches immediately to the next action.",
        },
        {
          type: "table",
          headers: ["Band", "Content", "Set", "Actions", "On", "Test time", "Decrease"],
          rows: rows,
        },
        {
          type: "h2",
          text: "Sum encode, outside the answer clock",
        },
        {
          type: "table",
          headers: ["Band", "Set", "Actions", "Encode", "Answer clock"],
          rows: [
            ["High Performance Sum C4", "T1–T2", "10", "4 s", "100.00 s"],
            ["High Performance Sum C4", "T3–T5", "10", "3 s", "100.00 s"],
            ["Elite Sum C4", "T1–T5", "12", "3 s", "120.00 s"],
            ["World Class Sum C5", "T1–T5", "15", "3 s", "150.00 s"],
          ],
        },
      ],
    };
  }

  function pageTiming() {
    return {
      kicker: "Reference",
      title: "Timing tables",
      lead:
        "Keep this page open while coaching if athletes ask “how long do I have?”",
      blocks: [
        {
          type: "h2",
          text: "Shared results timing (all bands)",
        },
        {
          type: "table",
          headers: ["Phase", "Duration"],
          rows: [
            ["Processing animation", "~4.0 s"],
            ["Results rings on wall", "~4.0 s"],
          ],
        },
        {
          type: "h2",
          text: "Entry / Activated / HP Players cue clock",
        },
        {
          type: "table",
          headers: ["Set", "Actions", "On", "Test time"],
          rows: ENTRY_TIMING.map(function (r) {
            return [r.set, "10", r.on, r.clock10];
          }),
        },
        {
          type: "h2",
          text: "Elite Numbers & Divergent",
        },
        {
          type: "table",
          headers: ["Set", "Actions", "On", "Test time"],
          rows: ELITE_TIMING.map(function (r) {
            return [r.set, "12", r.on, r.clock12];
          }),
        },
        {
          type: "h2",
          text: "World Class Numbers & Divergent",
        },
        {
          type: "table",
          headers: ["Set", "Actions", "On", "Test time"],
          rows: ELITE_TIMING.map(function (r) {
            return [r.set, "15", r.on, r.clock15];
          }),
        },
        {
          type: "h2",
          text: "Elite Players 2",
        },
        {
          type: "table",
          headers: ["Set", "Actions", "On", "Test time"],
          rows: ELITE_P2_TIMING.map(function (r) {
            return [r.set, "10", r.on, r.clock];
          }),
        },
        {
          type: "h2",
          text: "Sum encode & budgets",
        },
        {
          type: "table",
          headers: ["Band", "Encode", "Answer budget", "Actions"],
          rows: [
            ["HP Sum", "4 s (T1–T2) / 3 s (T3–T5)", "100 s / test", "10"],
            ["Elite Sum", "3 s every set", "120 s / test", "12"],
            ["World Class Sum", "3 s every set", "150 s / test", "15"],
          ],
        },
        {
          type: "p",
          text:
            "Realtime Play shows the content and arms that goal area together. A correct finish switches immediately to the next action. Unfinished actions become Wrong when the test clock ends.",
        },
      ],
    };
  }

  function pageManual() {
    return {
      kicker: "Operator tool",
      title: "Manual Coach",
      lead:
        "Manual lets you light Goal Areas yourself for demonstration — useful before a first Entry session.",
      blocks: [
        {
          type: "steps",
          items: [
            "Open the Manual tab.",
            "Press Start Manual (camera / player warm in the background).",
            "Press Area A and/or Area B to open that half’s camera view.",
            "Tap a mouth (A1–A6 / B1–B6) to show a Foundation-sized pass + Goal Area together.",
            "Stop Manual when the demo is done — the session video is saved like a normal Play Stop.",
          ],
        },
        {
          type: "callout",
          kind: "tip",
          html:
            "<strong>Teaching tip.</strong> Show one Correct Goal Area bounce/return finish in Manual before starting Entry Players so athletes know what “in” feels like. The camera recording is kept when you Stop Manual.",
        },
      ],
    };
  }

  function pageTips() {
    return {
      kicker: "Floor craft",
      title: "Quick tips for coaches",
      lead: "Short reminders that save session time.",
      blocks: [
        {
          type: "h2",
          text: "Before Play",
        },
        {
          type: "steps",
          items: [
            "Confirm the athlete’s unlocked Component on the booking / progress.",
            "Restart Realtime Play after Goal Area or HIP calibration changes.",
            "Explain the one rule for the set in one sentence (examples below).",
          ],
        },
        {
          type: "table",
          headers: ["Set type", "One sentence"],
          rows: [
            [
              "Players (normal)",
              "Only kick the pass image — ignore teammates and opponents.",
            ],
            [
              "Players (dual-goal AP)",
              "Two legal passes are lit — either is Correct; we measure Left vs Right preference.",
            ],
            ["Numbers", "Always clear the lowest number left on the wall."],
            ["Divergent", "Kick the screen that does not belong."],
            ["Sum", "Remember the red number, then kick a pair that adds to it."],
            ["Offside traps (HP)", "If you see the trap cross, stay disciplined — still pick the legal pass (never mixed with AP)."],
          ],
        },
        {
          type: "h2",
          text: "During Play",
        },
        {
          type: "p",
          text:
            "If Wrong repeats on the same mouth, check ball depth into the Goal Area, not only kick power. If one field is done, you can Stop that field while the other continues (independent mode).",
        },
        {
          type: "h2",
          text: "After finals",
        },
        {
          type: "p",
          text:
            "Watch for unlock of the next T-set or band. Celebrate briefly, then restate the new rule if the Component changed (Players → Numbers, etc.).",
        },
      ],
    };
  }

  var PAGES = {
    welcome: pageWelcome,
    basics: pageBasics,
    "field-goals": pageFieldGoals,
    "level-map": pageLevelMap,
    foundation: pageFoundation,
    entry: pageEntry,
    activated: pageActivated,
    hp: pageHp,
    elite: pageElite,
    world: pageWorld,
    "players-formations": pagePlayersFormations,
    unlock: pageUnlock,
    results: pageResults,
    timing: pageTiming,
    "actions-times": pageActionsTimes,
    "ap-fac": pageApFac,
    manual: pageManual,
    tips: pageTips,
  };

  var PAGE_IDS = NAV.filter(function (n) {
    return n.id;
  }).map(function (n) {
    return n.id;
  });

  function splitDocSrc(src) {
    var raw = String(src || "");
    var hashAt = raw.indexOf("#");
    if (hashAt < 0) return { url: raw, hash: "" };
    return { url: raw.slice(0, hashAt), hash: raw.slice(hashAt + 1) };
  }

  function DocsEmbed(props) {
    var parts = splitDocSrc(props.src);
    var htmlState = useState("");
    var html = htmlState[0];
    var setHtml = htmlState[1];
    var failState = useState(false);
    var failed = failState[0];
    var setFailed = failState[1];
    var frameRef = useRef(null);

    useEffect(
      function () {
        var cancelled = false;
        setHtml("");
        setFailed(false);
        if (!parts.url) {
          setFailed(true);
          return undefined;
        }
        fetch(parts.url, { credentials: "same-origin", cache: "no-store" })
          .then(function (res) {
            if (!res.ok) throw new Error("doc " + res.status);
            return res.text();
          })
          .then(function (text) {
            if (!cancelled) setHtml(text);
          })
          .catch(function () {
            if (!cancelled) setFailed(true);
          });
        return function () {
          cancelled = true;
        };
      },
      [parts.url]
    );

    function scrollToHash() {
      if (!parts.hash || !frameRef.current) return;
      try {
        var doc = frameRef.current.contentDocument;
        var target = doc && doc.getElementById(parts.hash);
        if (target) target.scrollIntoView();
      } catch (e1) {}
    }

    var frameProps = {
      ref: frameRef,
      className: "coach-guide-iframe",
      title: props.title || "Documentation",
      loading: "lazy",
      referrerPolicy: props.referrerPolicy || "no-referrer-when-downgrade",
      allow: "fullscreen",
      onLoad: scrollToHash,
      style: {
        width: "100%",
        height: props.height || "78vh",
        minHeight: "520px",
        border: "1px solid #334155",
        borderRadius: "10px",
        background: "#0f172a",
      },
    };
    // srcDoc keeps the formations page visible even when the public host
    // sends X-Frame-Options: DENY and a normal iframe is refused.
    if (html) frameProps.srcDoc = html;
    else if (failed) frameProps.src = props.src;
    else frameProps.src = "about:blank";
    return h("iframe", frameProps);
  }

  function renderBlocks(blocks) {
    return (blocks || []).map(function (b, idx) {
      if (b.type === "p") {
        return h("p", { key: idx }, b.text);
      }
      if (b.type === "h2") {
        return h("h2", { key: idx }, b.text);
      }
      if (b.type === "h3") {
        return h("h3", { key: idx }, b.text);
      }
      if (b.type === "callout") {
        return h("div", {
          key: idx,
          className: "coach-guide-callout" + (b.kind ? " " + b.kind : ""),
          dangerouslySetInnerHTML: { __html: b.html },
        });
      }
      if (b.type === "steps") {
        return h(
          "ol",
          { key: idx, className: "coach-guide-steps" },
          b.items.map(function (item, i) {
            return h("li", { key: i }, item);
          })
        );
      }
      if (b.type === "map") {
        return h(
          "div",
          { key: idx, className: "coach-guide-map" },
          b.items.map(function (it, i) {
            return h("span", { key: i }, h("em", null, it.em), it.text);
          })
        );
      }
      if (b.type === "grid") {
        return h(
          "div",
          { key: idx, className: "coach-guide-grid" },
          b.cards.map(function (c, i) {
            return h(
              "div",
              { key: i, className: "coach-guide-card" },
              c.image
                ? h("img", {
                    src: c.image.src,
                    alt: c.image.alt,
                    loading: "lazy",
                  })
                : null,
              h("h4", null, c.title),
              h("p", null, c.text)
            );
          })
        );
      }
      if (b.type === "figure") {
        return h(
          "figure",
          { key: idx, className: "coach-guide-figure" },
          h("img", { src: b.image.src, alt: b.image.alt, loading: "lazy" }),
          b.caption ? h("figcaption", null, b.caption) : null
        );
      }
      if (b.type === "iframe") {
        return h(DocsEmbed, {
          key: idx,
          src: b.src,
          title: b.title || "Documentation",
          height: b.height,
          referrerPolicy: b.referrerPolicy,
        });
      }
      if (b.type === "table") {
        return h(
          "div",
          { key: idx, className: "coach-guide-table-wrap" },
          h(
            "table",
            null,
            h(
              "thead",
              null,
              h(
                "tr",
                null,
                b.headers.map(function (hd, i) {
                  return h("th", { key: i }, hd);
                })
              )
            ),
            h(
              "tbody",
              null,
              b.rows.map(function (row, ri) {
                return h(
                  "tr",
                  { key: ri },
                  row.map(function (cell, ci) {
                    return h("td", {
                      key: ci,
                      dangerouslySetInnerHTML:
                        typeof cell === "string" && cell.indexOf("<") >= 0
                          ? { __html: cell }
                          : undefined,
                    }, typeof cell === "string" && cell.indexOf("<") >= 0
                      ? null
                      : cell);
                  })
                );
              })
            )
          )
        );
      }
      return null;
    });
  }

  function CoachGuidePanel() {
    var pageState = useState("welcome");
    var pageId = pageState[0];
    var setPageId = pageState[1];
    var mainRef = useRef(null);

    useEffect(
      function () {
        if (mainRef.current) {
          mainRef.current.scrollTop = 0;
        }
      },
      [pageId]
    );

    var factory = PAGES[pageId] || pageWelcome;
    var page = factory();
    var idx = PAGE_IDS.indexOf(pageId);

    return h(
      "div",
      { className: "coach-guide-shell" },
      h(
        "div",
        { style: { marginBottom: 14 } },
        h(
          "div",
          {
            style: {
              display: "flex",
              flexWrap: "wrap",
              gap: 10,
              alignItems: "center",
              justifyContent: "space-between",
            },
          },
          h(
            "div",
            null,
            h(
              "h2",
              { className: "text-2xl font-black gold-accent", style: { margin: 0 } },
              "Coach Guide"
            ),
            h(
              "p",
              {
                style: {
                  margin: "6px 0 0",
                  color: "#9eacc0",
                  fontSize: 13,
                  maxWidth: "62ch",
                },
              },
              "Handbook for running every SIMUST band — scenarios, timings, and unlock path."
            )
          ),
          h("span", { className: "coach-guide-badge gold" }, "Docs")
        )
      ),
      h(
        "select",
        {
          className: "coach-guide-mobile-select",
          value: pageId,
          onChange: function (e) {
            setPageId(e.target.value);
          },
        },
        PAGE_IDS.map(function (id) {
          var item = NAV.filter(function (n) {
            return n.id === id;
          })[0];
          return h("option", { key: id, value: id }, item ? item.label : id);
        })
      ),
      h(
        "div",
        { className: "coach-guide" },
        h(
          "nav",
          { className: "coach-guide-nav", "aria-label": "Guide sections" },
          h("div", { className: "coach-guide-nav-title" }, "Contents"),
          NAV.map(function (item, i) {
            if (item.group) {
              return h(
                "div",
                { key: "g" + i, className: "coach-guide-nav-group" },
                item.group
              );
            }
            return h(
              "button",
              {
                key: item.id,
                type: "button",
                className: pageId === item.id ? "active" : "",
                onClick: function () {
                  setPageId(item.id);
                },
              },
              item.label
            );
          })
        ),
        h(
          "main",
          { className: "coach-guide-main", ref: mainRef },
          h("div", { className: "coach-guide-kicker" }, page.kicker),
          h("h1", null, page.title),
          page.lead ? h("p", { className: "coach-guide-lead" }, page.lead) : null,
          renderBlocks(page.blocks),
          h(
            "div",
            { className: "coach-guide-pager" },
            h(
              "button",
              {
                type: "button",
                disabled: idx <= 0,
                onClick: function () {
                  if (idx > 0) setPageId(PAGE_IDS[idx - 1]);
                },
              },
              "← Previous"
            ),
            h(
              "button",
              {
                type: "button",
                disabled: idx < 0 || idx >= PAGE_IDS.length - 1,
                onClick: function () {
                  if (idx >= 0 && idx < PAGE_IDS.length - 1) {
                    setPageId(PAGE_IDS[idx + 1]);
                  }
                },
              },
              "Next →"
            )
          )
        )
      )
    );
  }

  global.CoachGuidePanel = CoachGuidePanel;
})(window);
