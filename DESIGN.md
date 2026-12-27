---
name: Dream Academy
description: Apple-style grouped cards in the academy's own colours, with sessions left as the one big number.
source: static/app.css
---

# Design System: Dream Academy (v15)

Everything lives in `static/app.css` (tokens and components) and `templates/_ui.html` (macros). Read those for exact values; this page says why and what to keep.

## Idea

It should feel like an app that came with the phone: system font, grouped cards on a soft grey page, translucent bars, sheets you can drag away. The colours are the logo's: baby blue for state, charcoal for the two dark cards (money, member).

## Rules

1. **Sessions left is a number in a ring.** Always `sessions(left, total)`. The ring empties as sessions are used, turns amber near the end and red when the package is over. Never draw a box per session.
2. **One accent.** Baby blue marks next, active, focused or linked. Amber, red and green only mean warning, problem and done.
3. **Palette is fixed.** Use the RGB-triplet variables (`rgb(var(--acc) / .2)`), never new hex. Light and dark share the names.
4. **System font.** Montserrat is only for the DREAM ACADEMY wordmark. Large text gets tighter tracking; Arabic gets none.
5. **No emojis.** Icons are inline SVG from `_icons.html`.

## Pieces

| Class | Use |
| --- | --- |
| `sheet`, `sheet-hd`, `rows`, `row` | a card, its title, its lines; a row ends in its action |
| `ledger` | 2 to 4 figures side by side |
| `statement`, `member` | the charcoal money card and player card |
| `ses` (`sm`, `lg`, `xl`) | sessions ring; `go` animates it once, big sizes only |
| `btn-ink`, `btn-line`, `btn-quiet`, `btn-danger`, `btn-wa` | main, second, text-only, destructive, WhatsApp |
| `ovl` + `panel` | bottom sheet on the phone (drag the header down to close), dialog on a laptop |
| `seg`, `da-tab`, `tag` | switch, filter chip, status |

Touch targets are at least 38px, normally 44px.

## Motion

- Press: scale .97 in 160ms. Sheets: 360ms with `--ease-drawer`. Page change: 200ms fade. Ring: 900ms, once per page.
- Only `transform` and `opacity` move, plus the ring's stroke. Lists people open all day do not animate.
- Reduced motion, reduced transparency and high contrast settings are respected.

## Arabic

- Use logical properties (`margin-inline-start`, `ms-auto`, `text-start`).
- `.num` lets each line pick its own direction, so digits and Arabic sentences both read correctly.
- Inside an HTML attribute write `t('key')|tojson|forceescape`. Without `forceescape` the quotes break the attribute and a delete button stops asking first.
