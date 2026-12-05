# Dashboard design research

Research date: 2026-11-28

## Recommendation

Use the existing FastAPI/Jinja server-rendered architecture, add a small set of reusable Jinja macros, and implement a Zehnlabs-specific design system in the local dashboard stylesheet. Do **not** add a client-side application framework, toast library, or runtime CDN dependency.

If the team wants utility-class authoring as a long-term standard, Tailwind CSS 4 is the only strong framework fit: the public Zehnlabs site already uses Tailwind-style utilities and Tailwind's CLI emits a static, zero-runtime CSS file from Jinja templates. It should be a build-only dependency and the compiled CSS should be shipped in the image; Node must not be required at runtime. For this redesign, however, introducing Node, a package manifest, a lockfile, a new image build stage, and utility classes across every template is more machinery than the current small dashboard needs. A focused token/component stylesheet plus Jinja macros provides the same visual result with less operational surface.

This is not a recommendation to keep the current CSS. The current stylesheet is only a browser reset with table borders. The redesign still needs a real layout shell, navigation, page headers, cards, status badges, responsive tables, form groups, action hierarchy, empty states, alerts, confirmation panels, and accessible focus states.

## Brand system observed on zehnlabs.com

The following values come directly from the current [Zehnlabs home page](https://zehnlabs.com/) and its first-party compiled stylesheet at `https://zehnlabs.com/_astro/about.BoOPNsx5.css`.

- Typography: `Inter Variable`, with `Inter`, system UI, and sans-serif fallbacks. The site self-hosts variable WOFF2 files and uses weights 100–900. Inter is designed for detailed interfaces, provides tabular numbers and a slashed-zero feature, and is distributed under the SIL Open Font License ([official Inter site](https://rsms.me/inter/)). The dashboard should self-host only the Latin variable subset and use `font-variant-numeric: tabular-nums` for dates, IDs, quantities, and counts.
- Primary palette: blue 50 `#eff6ff`, 100 `#dbeafe`, 200 `#bfdbfe`, 300 `#93c5fd`, 500 `#3b82f6`, 600 `#2563eb`, 700 `#1d4ed8`, 800 `#1e40af`, and 900 `#1e3a8a`.
- Neutral palette: slate 50 `#f8fafc`, 200 `#e2e8f0`, 600 `#475569`, and 900 `#0f172a`, with white surfaces.
- Shape and depth: rounded controls, pill primary actions, 12–16 px card radii, pale borders/rings, and restrained shadows. Marketing cards use light gray/blue surfaces; the top navigation is white and lightly translucent.
- Spacing and layout: centered content up to roughly 1280 px, generous whitespace, compact labels, and clear section separation.
- Interaction: blue focus rings with an offset, blue hover states, and controls at least 44 px high in the public navigation.
- Logo: the public site uses `/images/logo.png`. The dashboard should use a local Zehnlabs mark/wordmark rather than recreating the logo as text.
- Gradients: the marketing site uses blue gradients for promotional sections. In the operational dashboard, reserve gradients for the login/empty-state backdrop at most; data, status, and trading actions should stay on calm solid surfaces.

## Repository constraints that drive the choice

- The UI is a small, authenticated, server-rendered Jinja application with ten templates and one stylesheet. FastAPI, Jinja, and static-file serving are already installed.
- The Content Security Policy allows scripts, styles, images, and connections only from `'self'`. CDN-loaded frameworks, fonts, and toast scripts would require weakening that policy.
- The production-image tests require no Node runtime. Any CSS tool must therefore run only during development/build and commit or copy its generated artifact into the Python image.
- Forms use ordinary POST/redirect workflows with CSRF and duplicate-request protection. Full-page responses already provide durable success, warning, and error feedback.
- This is a financial/trading control surface. Preview and live-rebalance actions need persistent review and confirmation, not transient notifications.

## Framework and package evaluation

| Option | Fit | Decision |
| --- | --- | --- |
| Tailwind CSS 4 CLI | Excellent brand match. The official CLI scans HTML/templates and writes a static, zero-runtime CSS file. Tailwind requires complete literal class names, which matters for Jinja conditionals ([CLI](https://tailwindcss.com/docs/installation/tailwind-cli), [class detection](https://tailwindcss.com/docs/detecting-classes-in-source-files)). | Good future build-time standard, but defer unless the project accepts Node/build-tooling overhead. |
| Bootstrap 5.3 | Mature grids, forms, tables, alerts, navigation, utilities, and CSS-variable customization ([official docs](https://getbootstrap.com/docs/5.3/getting-started/introduction/), [CSS variables](https://getbootstrap.com/docs/5.3/customize/css-variables/)). | Reject for this redesign: it adds a broad visual/API surface and would still require substantial overrides to look like Zehnlabs. |
| Pico CSS | Small and semantic, but its own official documentation now states that Pico CSS is no longer maintained ([official docs](https://picocss.com/docs)). | Reject. |
| htmx | A natural match for server-rendered HTML and supports progressive enhancement ([official docs](https://htmx.org/docs/)). | Do not add yet. The requested UX can be achieved with normal HTML forms and redirects; partial rendering, cache variation, focus restoration, and new route behavior would expand scope. |
| Alpine.js | Useful for small client-side disclosure/filter state ([official docs](https://www.alpinejs.dev/start-here)). | Do not add. The dashboard has no interaction that justifies another script dependency, and inline Alpine expressions would conflict with the current strict CSP. |
| Toast library | Useful for transient client-side events. | Reject for action outcomes. Server-rendered alerts are persistent, linkable, and safer for trading workflows. If live updates are added later, announce non-blocking changes with `role="status"`; W3C specifically recommends programmatically determinable status messages ([WCAG status messages](https://www.w3.org/WAI/WCAG22/Understanding/status-messages.html)). |

Jinja macros are the useful existing framework feature here. Macros behave like reusable functions inside templates and can centralize badges, alerts, page headings, empty states, action buttons, and definition lists without introducing a client runtime ([Jinja template documentation](https://jinja.palletsprojects.com/en/stable/templates/#macros)).

## UX design for this dashboard

### Information architecture

Keep the four top-level destinations, but rename and organize them around user intent:

1. **Overview** — operating mode, readiness, Account state, pending actions, and recent Runs.
2. **Accounts** — saved Account details and actions, with explicit add and edit modes.
3. **Activity** — queued, running, completed, cancelled, and interrupted Account actions.
4. **Runs** — complete retained audit/history and detailed broker-plan/results.

Use a persistent desktop sidebar and a compact mobile top bar. Show the active destination with `aria-current="page"`, not color alone. Keep the trading mode visible in the shell at all times: a neutral blue `PAPER` badge for paper mode and a high-salience amber/red `LIVE` badge with text, never only a colored dot.

### Page hierarchy

- Every page gets one `h1`, a one-sentence purpose, and relevant primary actions in the page header.
- Overview leads with readiness and exceptions, then compact operational counts, then recent activity. Healthy services should be scannable; degraded or blocked services need plain-language next actions.
- Accounts should use one card/row per Account. Saved Accounts are read-only until the user selects Edit; newly discovered Accounts use constrained Strategy and Replacement Set selects. Separate import/export into a lower-priority section and show trading actions only after an Account is saved.
- Activity and Runs use responsive data tables on wider screens and readable stacked rows on narrow screens. Add captions or accessible names and `scope="col"` to headers; W3C notes that header/data relationships must be explicit ([WAI tables tutorial](https://www.w3.org/WAI/tutorials/tables/)).
- Detail pages use a summary panel first, followed by clearly labeled planned sells, planned buys, execution, and notes. Empty groups say `None`; they do not disappear.

### Action safety

- Visually distinguish navigation links, low-risk secondary actions, and actions that may reach the broker.
- Preview is the normal primary action because it cannot place or cancel orders. Live rebalance is visually high-salience and always keeps the existing review/confirmation step.
- Confirmation pages restate Account, Strategy, Replacement Set, mode, action, and exact execution timing immediately above the final button. WCAG guidance for financial submissions calls for review/confirmation/correction before finalizing ([WCAG error prevention](https://www.w3.org/WAI/WCAG22/Understanding/error-prevention-legal-financial-data.html)).
- Cancellation text must say it cancels the pending action, not broker orders.

### Feedback and accessibility

- Use persistent inline alerts near the page heading. Errors use `role="alert"`; successful/non-urgent results use `role="status"`.
- Use text plus icon/status label; never encode healthy/degraded/failed only by color.
- Give all interactive controls a visible two-pixel focus outline with offset. W3C identifies a solid 2 px perimeter as the simplest robust focus treatment ([focus appearance guidance](https://www.w3.org/WAI/WCAG22/Understanding/focus-appearance)).
- Make controls at least 40–44 px high and keep pointer targets at least 24 by 24 CSS px, with spacing ([WCAG target-size minimum](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum)).
- Keep normal body text at 16 px, control labels at 14 px or larger, and secondary metadata at 13 px or larger.
- Preserve semantic HTML and logical DOM order; responsive visual reflow must not create a surprising keyboard focus order ([WCAG focus order](https://www.w3.org/WAI/WCAG22/Understanding/focus-order.html)).
- Support `prefers-reduced-motion`; animations should be limited to short hover/focus transitions and mobile-navigation disclosure.

## Suggested implementation boundary

1. Add locally served brand assets: Zehnlabs logo and the Inter Latin variable WOFF2 file, with their source/license recorded.
2. Define CSS custom properties for brand colors, semantic status colors, typography, spacing, radii, shadows, and focus treatment.
3. Add Jinja macros for icon markup, status badges, flash messages, page headers, empty states, and buttons.
4. Rework the shared shell and all templates using semantic regions and consistent components; keep route contracts and trading behavior unchanged.
5. Add only minimal local JavaScript if a mobile navigation disclosure cannot be implemented accessibly with native HTML. No data mutation should depend on JavaScript.
6. Extend web acceptance tests for active navigation, landmarks, table headers/captions, alert roles, and critical confirmation copy. Validate desktop and narrow mobile layouts in a real browser.

## Explicitly not recommended

- No SPA rewrite, React/Vue/Svelte, external identity, or JSON API layer.
- No CDN assets and no CSP relaxation.
- No dashboard auto-refresh or background polling in this styling pass.
- No ephemeral toast for trading outcomes, readiness failures, or validation errors.
- No icon-only trading controls.
