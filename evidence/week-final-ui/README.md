# UI evidence — the SPA, 40 screenshots

The UI is **half the grade** (`design/13` §9) and 50% of that is a peer vote, so this directory
is the record that it works — on a phone as well as a laptop, in dark mode as well as light, and
when things go wrong as well as when they go right.

Filenames are the labels from the session that captured them; `t1`…`t40` is capture order, not
importance. Grouped below by what each set is for.

## Start here — the six that carry a demo

| | |
|---|---|
| `t1-first-run.png` | the landing state a peer voter sees first |
| `t9-writing.png` | a live generation, mid-stream |
| `t13-auto-search.png` | the agent path — web search firing without being asked for |
| `t11-artifact-panel.png` | a generated file, opened in the panel |
| `t8-ops-live.png` | the operations console under load |
| `t21-mobile-375.png` | the whole thing at 375 px, because that is what people will vote from |

## Chat behaviour

`t1-first-run` · `t9-writing` · `t2-stop` (the Stop button mid-answer) · `t3-edit` (editing a sent
message) · `t12-revision` (asking for a change to an artifact) · `t19-focus-composer`
· `t39-newuser-1440` · `t40-signin-dialog`

## Markdown and diagrams

The largest group, because rendering model output safely is where the UI work actually went —
see `design/research/ui-rendering.md` for the mid-stream exfiltration window this had to close.

`t4-mermaid` · `t6-dark-rendered` · `t5-dark-mermaid` · `t23-dark-codeblock`
· `t16-complex-diagram` · `t17-diagram-fullscreen` · `t18-diagram-zoom-pan`
· `t20-mermaid-in-file` · `t35-diagram-fullscreen-375`

**Before / after pairs — a defect caught, then fixed:**

| Before | After | |
|---|---|---|
| `t36-diagram-dark-stale.png` | `t37-diagram-dark-fixed.png` | a diagram not re-rendering on theme change |
| `t28-mermaid-1440.png` | `t29-mermaid-1440-after.png` | diagram layout at 1440 px |
| — | `t15-diagram-fixed.png` | the earlier diagram fix |

These pairs are worth more than the clean screenshots. A reviewer has seen a hundred shots of a
working UI; a shot of something broken beside the same view fixed is evidence of a process.

## Artifacts — generated files

`t10-panel` · `t11-artifact-panel` · `t14-pptx-panel` · `t31-artifact-csv`
· `t32-artifact-svg-and-list` · `t30-artifact-cards-1440` · `t33-artifact-375`
· `t34-artifact-768` · `t38-artifact-dark-375`

## Responsive and dark mode

`t21-mobile-375` · `t27-tablet-768` · `t22-desktop-after` · `t28`/`t29` at 1440
· dark: `t5`, `t6`, `t23`, `t36`–`t38`

## Failure states — deliberately captured

`t24-413-desktop` · `t25-413-mobile` · `t26-413-mobile-light` — an oversized upload refused with
**413**, shown at three viewports. The gateway rejects it before a slot is taken
(`design/13` §2b); these show what the user is told about it.

`t7-ops-disabled.png` — `/ops` for someone who is not an operator. **The refusal is a 404, not a
403**, and the console renders an explanation rather than a broken dashboard. Compare `t8-ops-live`.

## What these do not show

Screenshots prove the UI renders, not that it is correct under load or over time. For that see
`../week-final-deploy/` (the deployed system under Artillery) and `../local-break/` (what happens
when it is deliberately attacked). The UI behaviours tested there and **not** visible here are the
`cut_off` truncation notice, the Stop-releases-the-slot path, and artifact generation end to end.
