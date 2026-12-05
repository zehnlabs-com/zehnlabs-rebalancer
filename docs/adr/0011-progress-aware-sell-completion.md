# Sell completion uses a rolling inactivity deadline

## Status

Accepted.

## Decision

After the complete sell leg has been submitted, the rebalancer waits for every
required sell to be confirmed filled. The five-minute deadline measures
inactivity, not total elapsed time: any valid increase in the combined filled
quantity across the stored sell handles resets the deadline. There is no
absolute maximum duration while fills continue to make progress.

Every status observation must match the exact stored handle set. Missing,
duplicate, unexpected, or contradictory evidence fails closed. A cancelled,
rejected, or otherwise terminal incomplete sell fails immediately. Blank or
unknown broker statuses remain working and never count as fills.

No buy is planned or submitted until every required sell is confirmed filled.
When sell completion fails, the run does not cancel its newly placed sells; the
durable result records the best available final evidence so the dashboard can
warn that orders may still be active.

After all sells are confirmed filled, that snapshot is final for the run and
the rebalancer stops reading the completed sell handles. It explicitly refreshes
cash and positions from IBKR before buy planning, making one initial request and
up to five retries 30 seconds apart. Average sell fill price is display-only and
does not determine the buy budget.

## Consequences

Large or illiquid sells may keep a run active beyond five total minutes when
shares continue to fill. A genuinely stalled sell still fails after five
consecutive minutes without additional filled shares. The durable run record
stores bounded final facts rather than an unbounded broker-event history.
Buy planning fails before placing orders if the post-sell Account-state refresh
does not succeed after all configured attempts.
