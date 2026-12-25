# Children of Nul: third-party material and its license

Two files in this repository are **not** MIT-licensed. They are adaptations of
material from another project, and they stay under that project's license:

| File | License |
|---|---|
| `boss_definitions_bundled/kenox_oro.json` | CC BY-SA 4.0 |
| `boss_definitions_bundled/force_experiment_v_0r.json` | CC BY-SA 4.0 |

Everything else in this repository, including the parser code that runs these
files and the other Children of Nul files (`vunsilla_akossa.json`,
`engine_antechamber.json`, which contain boss names, NPC ids and timers measured
from this project's own logs, with nothing taken from BARAS's mechanics), is
covered by this project's own MIT `LICENSE`.

## Source and attribution

- **Work:** the Children of Nul operation encounter definition
- **Author:** the BARAS project authors
- **Project:** https://github.com/baras-app/baras
- **Source file:** https://github.com/baras-app/baras/blob/v2026.12.16/core/definitions/encounters/operations/children_of_nul.toml
- **Upstream notice:** https://github.com/baras-app/baras/blob/v2026.12.16/NOTICE.md
- **License:** Creative Commons Attribution-ShareAlike 4.0 International
  (CC BY-SA 4.0), https://creativecommons.org/licenses/by-sa/4.0/ . The full
  text is in [`licenses/CC-BY-SA-4.0.txt`](licenses/CC-BY-SA-4.0.txt).

This project is independent. It is not affiliated with or endorsed by BARAS.

## What was changed

The two files are an adaptation of the upstream timers and counters:

- Translated from TOML into this project's JSON definition format.
- Source/target selectors, effect ids, ability ids, damage-taken conditions and
  effect-stack counters were mapped onto this project's condition types, which
  were extended to express them (`effect_ids`, `any_source`, `target_npc_ids`,
  `damage_taken`, `track_effect_stacks`; see `boss_definitions.py`).
- "Re-trigger while running" behaviour was made explicit (`retrigger`): upstream
  ignores a re-trigger unless the timer sets `can_be_refreshed`.
- Not carried over, because this project has no equivalent: `color`,
  `icon_ability_id`, and `show_at_secs` (display-only settings).
- The two stack counters' upstream `increment_on` entries (an ability trigger
  with an empty ability list) were left out; those counters take their value
  from the observed effect stacks instead.
- Four durations in `force_experiment_v_0r.json` were corrected against real
  logs (the Force Infused Clap and Crush repeats, and Crush and Clap
  after food), and one timer was added there: Implant Malfunction after food,
  which also replaces the running Implant Malfunction countdown.
- Four timers were added to `kenox_oro.json`, measured from a real log: the
  first Smash, the Light Echo's shield, and the two Remnant timers.

Anyone who redistributes or adapts those two files must keep this attribution,
link to the license, state their own changes, and license their adaptation
under CC BY-SA 4.0 or a compatible license. This notice is a practical summary,
not legal advice.

## What the license does not cover

Upstream's notice excludes SWTOR game material from its licenses, and this
project claims no rights in it either: boss and ability names, and the numeric
NPC, ability, effect and area ids, belong to their owners (Electronic Arts Inc.,
Broadsword Online Games Inc., Lucasfilm Ltd.). They appear here only as
factual identifiers so the parser can recognise what the game logs.

## Status of the data

Kenox Oro and Force Experiment V-0R have each been checked against two real
kills, on 8-player Story. Most timers landed within about a second of the event
they count down to, and four were corrected. That is two pulls per boss on
one difficulty: other difficulties, and timers that did not come up in those
pulls, are still unverified.
