# Dashboard design rules

The dashboard follows one rule: **the content leads, everything else steps back.** Use the tokens below in `tools/dashboard_assets/app.css`; do not write a raw font size, radius or colour in a component rule. The pixel office (`office.js`, `office/*.js` and the canvas) has its own drawing style and is not covered.

## Type

| Token | Size | Use |
|---|---|---|
| `--fs-xs` | 12px | Smallest text allowed: table heads, badges, timestamps, hints |
| `--fs-sm` | 13px | Secondary text, table cells, buttons, navigation |
| `--fs-md` | 14px | Body text and names |
| `--fs-lg` | 16px | Section titles |
| `--fs-xl` | 20px | Page title, stat values |

- Sans-serif everywhere. `--mono` is only for run IDs, agent IDs, hashes, file paths, commands, code and diffs.
- Weights: 400 and 600. No all-caps text and no letter spacing on labels.

## Colour and surface

- Colour means status: green is verified or completed, amber needs attention, red failed, blue open or in progress. The brand green also marks the primary button, the selected item and focus.
- Status is never colour alone: a word or an icon always goes with it.
- Surfaces are flat. No gradients, glow, background pattern or shadow, except a shadow on floating layers (popover, tooltip, toast, drawer).
- One border at most around a group. Separate items inside it with a hairline or space, not with another box. No coloured stripe on the side of a card.
- Two radii: `--radius` (10px) for panels, `--radius-sm` (6px) for controls and badges. Round dots stay round.
- Both themes must keep 4.5:1 contrast for text.

## Layout

- Above 860px: a 232px sidebar (brand, project picker, All projects, project sections, then settings, language and theme at the bottom), and a main column with a slim toolbar (path, demo badge, live state, last update, permission requests, refresh).
- 860px and below: the sidebar becomes a compact top bar and the sections scroll sideways in one row.
- Page order: title, one line of facts, what needs attention, then the full list or detail.
- No horizontal page scroll at 1440, 1280, 1024, 768 or 390px. Wide tables and the task board scroll inside their own container.

## Honest states

The redesign changes no meaning. Unknown stays "unknown" or "—", never 0. "Nothing needs attention" appears only when the data was read successfully. Demo data keeps its label. Observed overlap is never called time saved.
