---
title: Action state map (live state on action buttons)
tags: [docs, telemetry]
updated: 2026-12-18
---

# Action state map (live state on action buttons)

`sctelemetry/data/action_state_map.json` is the single source of truth for which telemetry field shows the state of a triggerable action. The bridge serves it at `GET /api/action-states` ([api-spec.md §8.5](api-spec.md#85-action-state-map-ship-capabilities-shield-faces)). The dashboard Controls panel reads it at runtime. Other clients (e.g. a hardware button panel) can load the same endpoint, ideally with a bundled fallback copy.

Rendering state never sends an action.

## File format

```json
{"version": 1,
 "groups": [{"id": "lights", "path": "vehicle.state.lights_enabled", "kind": "bool", "labels": ["OFF", "ON"],
             "actions": {"v_lights": "toggle", "v_lights_on": "on", "v_lights_off": "off"}, "verified": true}, ...],
 "stateless": ["mobiglas", "v_eject", "emote_*", ...],
 "semantics": {...}}
```

Paths are dotted into the proto3-JSON frame, using snake_case field names. These group fields are recognised:

| Field | Meaning |
|---|---|
| `path` | Field that holds the state. `a.b[*].c` means "field `c` of every element of list `b`". It is only used with `any_bool`. |
| `path_by_master` | `{NAVIGATION: path, SCM: path}`. The path is picked by the current `vehicle.state.master_mode.mode` (used by the advanced HUD). |
| `alt_path` | Read when `path` is absent, for example `turret.light_amplification` when not in a pilot seat. |
| `kind` | `bool`, `enum` or `availability` (an `{enabled, active}` object). `annunciator`, `value` (a number), `any_bool` (true if ANY `[*]` element is true). |
| `labels` | `bool`, `availability` and `any_bool` take `[off, on]`. `enum` takes `{KEY: label}`. |
| `prefix` | Enum prefix that is stripped before the `labels` / `on` / `active_when` lookup. |
| `on` | The enum keys that count as "on", for example `DEPLOYED` and `DEPLOYING` for gear. |
| `caution` | `on` or `off`: the state you normally do not want, for example doors open (`on`), door locks unlocked (`off`), a power system off (`off`), G-safe off (`off`), gear down (`on`, see `caution_unless`). Clients draw that state in the warning colour so it stands out from a plain on / off. Absent = neither state is a problem (lights, master mode). The OpenDeck plugin uses it and lets each key override it. The dashboard does not use it yet. |
| `caution_unless` | `{"path": "<dotted frame path>", "equals": <value>}`. The `caution` state is not a caution while the value at `path` equals `equals` (strict: `true` does not match `1`). A missing field never matches. Only the map's own `caution` is affected; a client's per-key override (`on` / `off`) ignores it. Used by `gear`: `{"path": "vehicle.state.flight.state.is_landed", "equals": true}`, so gear DOWN (and DEPLOYING, which also counts as on) is amber in flight and plain while landed. |
| `invert` | Flips the meaning of on. `decoupled` reads `ifcs_coupled`, so "on" = decoupled. |
| `sub` | `{path, false_label}`. When that field is `false`, ` · <false_label>` is appended, for example `NAV · SPOOLING`. |
| `format` | Format of a `value` group, for example `peak {v:.1f} G`. |
| `absent_label` | Text shown when the field is missing. The default is `N/A`. |
| `verified` | `true` means the field was seen changing while the player was in the vehicle in real recordings. A change that only happens when the vehicle frame reappears (entering a seat) does not count. `false` means the field was never seen changing and the link is inferred from the names. Even when `true`, the action-to-field link is inferred from the names, except for `v_lights`. |
| `known_issue` / `note` | Free text shown in the tooltip. |

`availability`: `active` → `ON`, `enabled` without `active` → `ARMED`, otherwise `OFF`. The group counts as on when it is enabled or active.

## Action semantics → "lit"

A button is **lit** (nominal green accent) when its action matches the current state:

| Spec | Lit when | Text |
|---|---|---|
| `toggle` | state is on | the state label (for example `ON`, `DOWN`) |
| `on` | state is on | the state label |
| `off` | state is off | the state label |
| `cycle` | never | the current value (for example `NAV`) |
| `show` | never | a related value (for example `peak 9.0 G`, `NOM`) |
| `{active_when: X}` | the enum key equals `X`, or for `any_bool` the result equals `X` | the state label |

## Resolved on the bridge: `GET /api/control-states`

The bridge resolves every mapped action against the live frame with the same rules as the OpenDeck plugin's `actionstate.js` (`sctelemetry/controlstate.py`), so a client can show the result instead of resolving it again:

```json
{"controls": [{"action_name": "v_lights", "group": "lights", "text": "ON", "tone": "lit", "on": true,
               "lit": true, "caution": false, "verified": true, "available": true, "reason": null}, ...],
 "frame_age_s": 0.1, "stale": false}
```

- One entry per mapped action, in map order. Stateless actions are not listed.
- `text`: what the button shows, at most 24 characters (`ON`, `DOWN`, `NAV · SPOOLING`, `peak 9.0 G`, `NO SHIP`, ...).
- `tone`: `lit`, `muted`, `caution`, `warn` (minor annunciator, spooling), `crit` (major annunciator) or `na`.
- `on`: `true` / `false` for two-state groups and annunciators, `null` for `value` groups, enums without an `on` list (master mode, operator mode) and every unavailable entry.
- `lit` and `caution` follow the tables above; caution outranks lit (`lit` is then `false`). `caution` uses the map's own `caution` and `caution_unless`.
- `verified`: the group's `verified` flag (`false` only when the map says `false`).
- `available` is `false` and `reason` says why: `"no data"` (no live frame: bridge stale or not streaming), `"no ship"` (a vehicle field and no vehicle), `"no <cap>"` (game data says the ship lacks the capability, text `NO MINING` etc.) or `"absent"` (the field is missing; text `N/A` or `absent_label`). `reason` is `null` when `available` is `true`.
- `frame_age_s`: seconds since the last frame, `null` before the first. `stale`: `true` when there is no live frame.

The list is only on this endpoint, not in `/api/snapshot` or the SSE stream: it is about four times the size of a whole snapshot (measured on the 2026-12-18 sample: about 19 KB for 100 actions against a 4.8 KB snapshot).

`actionstate.js` reads `caution_unless` too, so the plugin's own resolution and the bridge's give the same answer, gear DOWN while landed included (`tests/test_controlstate.py`).

## Rendering rules (dashboard, and later the plugin)

- **Text is always present.** State is never shown by color alone.
- Lit uses the nominal green accent. Not lit is muted. Annunciator `MINOR` / `MAJOR` use the warning / critical ink, and `SPOOLING` uses warning.
- Unknown or absent field: `N/A` (or `absent_label`) in grey. No vehicle: `NO SHIP`. Bridge stale or offline: `STALE`.
- After a press, the feedback (`OK` / `RATE LIMITED` / an error) owns the button for 1.5 s, then the state shows again. The game applies most actions within about 1 s, so the state flip doubles as press confirmation.
- `verified: false` adds a small `?` marker, and the tooltip says "State mapping unverified".
- `known_issue` (doors, door locks) is shown in the tooltip. If a trigger for such an action returns `FAILED`, the feedback reads `UNSUPPORTED`, not an error. The whole group then stays `N/A` for that ship class until the page reloads or Refresh is pressed (Refresh clears these verdicts, since a FAILED can be transient, e.g. ship powered off).
- Touch has no tooltips, so the dashboard also shows the notes (known issue, unverified mapping, no-hardware warning) of the focused or last-tapped button in a line pinned to the bottom of the Controls panel, and links them to the button with `aria-describedby`.
- Actions in `stateless` (globs allowed) are unchanged and show no state line.

## Verification status

Checked against the recordings on 2026-12-18:

- **Seen changing in the vehicle (`verified: true`):** `gimbals` (`weapons.settings.gimbals_locked`, 4 changes in the 2026-12-18 PTU 5.0.205 sample), `power_thrusters` and `power_weapons` (off and back on in a 2026-11-21 recording), `pip_lag` (8 toggles in a 2026-11-21 recording), `light_amp` (pilot seat field on and off in a 2026-11-21 recording; the turret `alt_path` was never seen changing).
- **Never seen changing (`verified: false`):** `prox` (`ifcs_proximity_assist` stays enabled and inactive in every recording), `power` (powerplants), `vtol` (it only changed on seat entry), `stagger`, `pip_fade`, `prec_lines`, `pip_single`, `adv_hud` (the last four only change in the first frames after seat entry, which is a default, not a toggle), and `transform`.
- **Doors and door locks:** from CL 13461600 (PTU 5.0.205) `vehicle.state.doors` is present, but on the RSI Perseus it read `OPENED` / `UNLOCKED` in every frame, even at 300 m/s. That is not proof the field tracks the doors, so both groups stay `verified: false` with the known issue. Older builds have no doors field and show `N/A`.
- **New groups, not yet seen changing:** `speed_limiter`, `gravity_comp`, `stability`, `ifcs_core`, `wind_comp`, `command` (the `ifcs_*` availability fields under `vehicle.state.flight.settings`) and `magnified_ui` (`weapons.settings.magnified_ui`, actions `v_weapon_ui_scale_*`). `v_ifcs_speed_limiter_up` / `_down` change the limit, not the on/off state, so they have no state.
- **Stateless:** `foip_*`, `hmd_*`, `tractor_beam_vehicle_*`, `v_salvage_*`, `v_mining_*`, `v_toggle_mining_laser_type` and `v_jettison_volatile_cargo`. The frame has no field for them.

## Operator modes and ship capabilities

From PTU 5.0 (CL 13273298) the frame carries the current mode in `actor.state.operator_mode`. The `operator` group reads it: `v_set_flight_mode`, `_mining_mode`, `_salvage_mode`, `_refuel_mode`, `_scan_mode` and `_quantum_mode` are lit when their mode is current, and the two `v_operator_mode_cycle_*` actions show the mode. Seen live as `COMBAT`, `SCANNING` and `QUANTUM_NAVIGATION` (2026-12-18, PTU 5.0.205, RSI Perseus). On builds without the field these buttons read `N/A`.

`v_set_guns_mode` stays on `operator_guns` (any `weapons.weapons[*].ready_to_fire`), which also works on older builds. The game answers `OK` to `v_set_mining_mode` / `_salvage_mode` / `_refuel_mode` even on ships without that hardware (verified: Prospector salvage/refuel, Perseus mining). So the buttons are gated by **game data** (`snapshot.capabilities`, see api-spec §8.5):

| Action | Capability |
|---|---|
| `v_set_mining_mode` | `mining` |
| `v_set_salvage_mode` | `salvage` |
| `v_set_refuel_mode` | `refuel` |
| `v_set_scan_mode` | `scan` |
| `v_set_quantum_mode` | `quantum` |
| `v_set_guns_mode` | `guns` |
| `v_set_flight_mode` | never gated |

When the capability is `false`, the button shows `N/A · no <cap>`, muted. It can still be pressed, and the tooltip warns that game data may be stale or the loadout may be modified. When `capabilities` is `null` (unknown class or no dataset), nothing is gated and the tooltip says so.

## Shield faces

`vehicle.state.shields.faces` has a variable length that follows the ship's face layout. It is **not** the generator count: Prospector has 1 face (bubble) and 3 generators, Perseus has 4 faces and 2 generators. `sctelemetry/data/shield_faces.json` (`GET /api/shield-faces`) describes the layout for each count:

- 1 face: a full ring, `BUBBLE`
- 2 faces: front/back halves
- 4 faces: quadrants
- 6 faces: quadrants plus top/bottom pips
- any other N: N equal segments

The face order is unspecified. The schema has `repeated float faces` with no name or position field, and nothing in the proto fixes an order. The only known index is face 3 (`F3`) = `LEFT` on 4-face ships, from a tuning test noted in `shield_faces.json`; the others stay `F1..Fn` until confirmed. The bridge adds no face names anywhere else. A class can be pinned with `overrides_by_class`. A face at ≤ 0 while the overall level is > 0 shows `DOWN` (critical).

## Tests

- `tests/test_dashboard_js.py` extracts the dashboard's `<script id="state-logic">` block and runs it in node on synthetic frames against the real JSON files. It covers every kind, lit rules, `N/A` / `NO SHIP` / `STALE`, unsupported, capability gating, and face layouts for 1/2/4/6/5 faces. It also pins the `verified` flags listed above, the doors known issue, the stateless globs and the `caution` list, and checks that no action is in two groups.
- `tests/test_controlstate.py` covers the bridge resolver and runs the same synthetic frames through `actionstate.js` in node (skipped without node or the plugin checkout), asserting identical text, tone, lit and caution. A second case checks that both sides agree on `caution_unless` (landed, not landed, flag missing or not exactly `true`).
- `tests/test_shipcaps.py` covers capability derivation from synthetic datasets, cache/mtime reload, and the endpoints.
